"""``ncpt run --detach``: the script runs elsewhere, and this machine can come back to it.

The host is the fake Hugging Face from ``test_providers_remote``: the run goes through the real bundle,
bootstrap script and home, in processes of its own. The script's jobs go to "box", a stand-in for a
provider whose jobs outlive whoever submitted them.
"""

from __future__ import annotations

import asyncio
import json
import os
import textwrap
import time
import tomllib
from pathlib import Path

import pytest
from test_providers_remote import hf, reap_fake_jobs  # noqa: F401
from typer.testing import CliRunner

import neocompute as nc
from neocompute import admin, credentials
from neocompute.cli import app as cli_app
from neocompute.config import get_config
from neocompute.core.job import JobState
from neocompute.core.state import get_store
from neocompute.engine import detached
from neocompute.errors import ComputeError, ConfigError

pytestmark = pytest.mark.skipif(os.name == "nt", reason="drives POSIX processes")

FARM = '''
import os
from neocompute.core.resources import ComputeOffer
from neocompute.providers import register_provider
from neocompute.providers.local import LocalProvider
from neocompute.storage.local import LocalStorage

LocalStorage.remote_accessible = True

class Box(LocalProvider):
    name = "box"
    local_filesystem = False

    @classmethod
    def from_config(cls, options, config):
        return cls(os.environ["BOX_ROOT"], store_dir=config.state_dir / "cache", **options)

    async def offers(self):
        return [ComputeOffer(provider="box", name="gpu", cpu=2, memory_gb=4, price_per_hour=0.0)]

    async def store(self):
        return None

register_provider("box", Box)
'''


@pytest.fixture
def project(hf, tmp_path, remote_home, monkeypatch):  # noqa: F811
    """A project directory to run scripts from, logged in to a host ("hf-fake") and to "box"."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "farm.py").write_text(FARM)
    monkeypatch.chdir(root)
    monkeypatch.setenv("BOX_ROOT", str(tmp_path / "box"))
    exec(FARM, {"__name__": "farm"})
    monkeypatch.setattr(detached, "own_requirements", lambda providers: [])  # they are installed here
    monkeypatch.setattr(detached, "HOSTS", ("hf-fake",))
    monkeypatch.setattr(detached, "CANCEL_SETTLE", 1.0)
    monkeypatch.setattr(
        credentials, "portable", lambda name: credentials.Portable({"BOX_TOKEN": "box-login"}) if name == "box" else "stays here"
    )
    nc.configure(auto_providers=["hf-fake", "box"], providers={"hf-fake": {"monthly_credits_usd": 2.0}})
    return root


def start(project, body, *args, **options):
    script = project / "train.py"
    script.write_text("import os, sys, time\nimport farm\nimport neocompute as nc\nfrom pathlib import Path\napp = nc.App('train')\n" + textwrap.dedent(body))
    return asyncio.run(detached.launch(script, list(args), env=["BOX_ROOT"], **{"timeout": 600, **options}))


def wait_for(check, timeout=60):
    deadline = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.3)
    return found


def refreshed():
    asyncio.run(admin.refresh_unfinished())
    return {r["function"]: r for r in admin.list_jobs()}


def test_a_script_runs_to_the_end_without_this_machine(project, remote_home):
    run = start(
        project,
        """
        @app.function(timeout=60)
        def square(x):
            return x * x

        @app.function(timeout=60)
        def left_running(path):
            time.sleep(3)
            Path(path).write_text("finished")

        if __name__ == "__main__":
            print("token", os.environ["BOX_TOKEN"], "args", sys.argv[1:], "results", [square.remote(x) for x in (2, 3)])
            left_running.spawn(sys.argv[1])
        """,
        str(project.parent / "marker"),
    )
    assert run.provider == "hf-fake" and run.sent == ["box"] and run.kept == {"hf-fake": "stays here"}
    call = nc.FunctionCall.from_id(run.call_id)
    call.get(timeout=120)
    log = call.logs()
    assert "token box-login" in log and "results [4, 9]" in log
    assert "waiting for 1 call(s) it left running" in log  # the script ended first
    assert (project.parent / "marker").read_text() == "finished"

    jobs = refreshed()
    assert jobs["run train.py"]["state"] == "succeeded"
    assert jobs["train.square"]["state"] == jobs["train.left_running"]["state"] == "succeeded"
    assert jobs["train.square"]["provider"] == "box" and jobs["train.square"]["run"] == run.call_id
    detail = asyncio.run(admin.job_detail(run.call_id))
    assert len(detail["started"]) == 3
    assert not (remote_home / "runs" / run.call_id).exists()  # nothing left behind once it was read


def test_jobs_of_a_live_run_are_shown_and_belong_to_it(project, remote_home):
    run = start(
        project,
        """
        @app.function(timeout=300)
        def slow():
            print("slow started", flush=True)
            time.sleep(200)

        slow.remote()
        """,
    )
    job = wait_for(lambda: refreshed().get("train.slow"))
    assert job["run"] == run.call_id and job["state"] in ("pending", "running")
    sealed = (remote_home / "runs" / run.call_id / "state").read_bytes()
    assert b"train.slow" not in sealed and b"jobs.json" not in sealed
    with pytest.raises(ComputeError, match="cancel that instead"):
        asyncio.run(admin.cancel_job(job["job_id"]))

    cancelled = CliRunner().invoke(cli_app, ["--state-dir", str(get_config().state_dir), "cancel", run.call_id])
    assert cancelled.exit_code == 0, cancelled.output
    states = {name: j["state"] for name, j in refreshed().items()}
    assert states == {"run train.py": "cancelled", "train.slow": "cancelled"}


def test_this_machine_takes_over_when_the_host_dies(project):
    run = start(
        project,
        """
        import signal

        @app.function(timeout=300)
        def slow():
            time.sleep(8)
            return "still here"

        slow.spawn()
        time.sleep(5)  # long enough for its state to be saved
        os.kill(os.getppid(), signal.SIGKILL)  # the machine goes away without a word
        os._exit(9)
        """,
    )
    wait_for(lambda: (jobs := refreshed()).get("train.slow") and jobs["run train.py"]["state"] == "failed")
    (job,) = get_store(get_config().state_dir).jobs_started_by(run.call_id)
    assert job.driver is None  # ours now
    assert nc.FunctionCall.from_id(job.call_id).get(timeout=60) == "still here"


def test_a_failing_script_fails_the_run(project):
    run = start(project, "raise ValueError('bad data')")
    call = nc.FunctionCall.from_id(run.call_id)
    with pytest.raises(RuntimeError, match="train.py exited with code 1"):
        call.get(timeout=120)
    assert "ValueError: bad data" in call.logs()


def test_cli_detach(project):
    (project / "hello.py").write_text("import sys; print('hello', sys.argv[1:])")
    base = ["--state-dir", str(get_config().state_dir)]
    result = CliRunner().invoke(cli_app, [*base, "run", "--detach", "--timeout", "10m", "hello.py", "--lr", "3"])
    assert result.exit_code == 0, result.output
    assert "You can close this machine now" in result.output and "given your logins for: box" in result.output
    call_id = next(w for w in result.output.split() if w.startswith("call-"))
    wait_for(lambda: nc.FunctionCall.from_id(call_id).status().state is JobState.SUCCEEDED)
    assert "hello ['--lr', '3']" in CliRunner().invoke(cli_app, [*base, "logs", call_id]).output


def test_what_is_sent(project, hf, monkeypatch):  # noqa: F811
    (project / ".env").write_text("SECRET=1")
    (project / "notes.txt").write_text("hi")
    run = start(project, "from pathlib import Path\nprint('files', sorted(p.name for p in Path('.').iterdir()))")
    call = nc.FunctionCall.from_id(run.call_id)
    call.get(timeout=120)
    assert "farm.py" in call.logs() and "notes.txt" in call.logs() and ".env" not in call.logs()
    logins = [p.read_text() for p in get_config().state_dir.rglob("*.json") if "box-login" in p.read_text()]
    assert not logins  # only the host was given them


def test_refuses_what_cannot_work(project, monkeypatch):
    with pytest.raises(FileNotFoundError):
        asyncio.run(detached.launch(project / "nope.py"))
    with pytest.raises(ConfigError, match="other than this one"):
        start(project, "", on="local")
    with pytest.raises(ConfigError, match="Not set in this shell: NOPE"):
        asyncio.run(detached.launch(project / "farm.py", env=["NOPE"]))
    monkeypatch.setattr(detached, "MAX_PROJECT_BYTES", 10)
    with pytest.raises(ConfigError, match="keep data in a volume"):
        start(project, "")
    assert not list((get_config().state_dir / "runs").glob("*.json"))


def test_script_metadata():
    source = '# /// script\n# requires-python = ">=3.11"\n# dependencies = [\n#   "torch>=2",\n#   "numpy",\n# ]\n# ///\nimport torch\n'
    assert detached.script_requirements(source) == ["torch>=2", "numpy"]
    assert detached.script_requirements("import torch\n") == []


def test_own_requirements_match_pyproject():
    project = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())["project"]

    def name(requirement):
        return requirement.split(">=")[0]

    assert set(detached._OWN) | {"typer", "rich"} == {name(r) for r in project["dependencies"]}  # those two: only the CLI
    for provider, package in detached._SDKS.items():
        assert [name(r) for r in project["optional-dependencies"][provider]] == [package]
    names = {r.split("==")[0] for r in detached.own_requirements(["modal", "runpod"])}
    assert names == {*detached._OWN, "modal"}


def test_google_and_colab_logins_stay_here():
    for name in ("gcp", "colab"):
        assert "stays on this machine" in credentials.portable(name)


def test_runs_file_is_private(project):
    run = start(project, "print('hi')")
    path = get_config().state_dir / "runs" / f"{run.call_id}.json"
    assert path.stat().st_mode & 0o077 == 0 and json.loads(path.read_text())["key"]

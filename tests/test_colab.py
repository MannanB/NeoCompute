"""Colab adapter against a fake Colab CLI.

The fake "runtime" runs each executed cell with a local Python, in a
directory standing in for ``/content``, so the real cells, run script,
bootstrap, storage and worker are exercised. ``uv`` and ``timeout`` are shims.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import neocompute as nc
from neocompute.core.job import FailureKind, JobHandle, JobState
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers import get_provider, register_provider
from neocompute.providers.colab import (
    MARKER,
    ColabCli,
    ColabProvider,
    NotEntitledError,
    SessionLostError,
    parse_usage,
    run_script,
)
from neocompute.storage import Storage

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake Colab runtime runs POSIX shell scripts")

app = nc.App("colab")
SECRET = "s3cret-value"


@app.function(timeout=1800)
def square(x):
    print(f"squaring {x}")
    return x * x


@app.function(timeout=1800)
def read_secret():
    return os.environ.get("NC_STORAGE_TOKEN")


@app.function(timeout=1800, gpu=nc.GPU(type="T4"))
def on_t4():
    return "t4"


@app.function(timeout=1800, gpu=nc.GPU(type="H100"))
def on_h100():
    return "h100"


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class SecretStorage(Storage):
    """File storage that, like S3, needs a credential on the remote side."""

    def remote_secrets(self) -> dict[str, str]:
        return {"NC_STORAGE_TOKEN": SECRET}


class FakeColab:
    """The ``ColabCli`` interface, with cells run as local processes."""

    def __init__(self, tmp: Path, balance: float = 50.0):
        self.balance = balance
        self.usage_error: str | None = None
        self.real_rates = {None: 0.08, "T4": 2.5, "H100": 20.0}
        self.denied: set[str] = set()
        self.sessions: dict[str, dict] = {}
        self.stopped: list[str] = []
        self.codes: list[str] = []
        self.uploads: list[str] = []
        shims = tmp / "shims"
        shims.mkdir()
        _exe(shims / "python", f'#!/bin/sh\nexec "{sys.executable}" -I "$@"\n')
        _exe(shims / "uv", '#!/bin/sh\nwhile [ "$1" != python ]; do shift; done\nshift\nexec python "$@"\n')  # skip `run --no-project --python X [--with R ...] python`
        _exe(
            shims / "timeout",
            "#!/bin/sh\nwhile [ $# -gt 0 ]; do case \"$1\" in --*) shift;; *) break;; esac; done\nshift\nexec \"$@\"\n",
        )
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NEOCOMPUTE") and k != "PYTHONPATH"}
        self.env["PATH"] = f"{shims}{os.pathsep}{self.env['PATH']}"

    def usage(self):
        if self.usage_error:
            raise InfrastructureError(self.usage_error)
        rate = sum(self.real_rates[s["gpu"]] for s in self.sessions.values())
        return {"balance": self.balance, "rate": rate, "assignments": float(len(self.sessions))}

    def new(self, name, gpu):
        if gpu in self.denied:
            raise NotEntitledError(f"Colab will not allocate {gpu}")
        self.sessions[name] = {"gpu": gpu, "pids": []}

    def execute(self, name, code, timeout=180):
        if name not in self.sessions:
            raise SessionLostError(f"{name} is gone")
        self.codes.append(code)
        done = subprocess.run([sys.executable, "-I", "-c", code], env=self.env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        line = [ln for ln in done.stdout.splitlines() if ln.startswith(MARKER)][-1]
        result = json.loads(line[len(MARKER) :])
        if "pid" in result:
            self.sessions[name]["pids"].append(result["pid"])
        return result

    def upload(self, name, local, remote):
        assert name in self.sessions
        self.uploads.append(Path(local).read_text())
        shutil.copy(local, remote)

    def stop(self, name):
        session = self.sessions.pop(name, None)
        if session is None:
            raise SessionLostError(name)
        self.stopped.append(name)
        for pid in session["pids"]:  # the VM goes away with everything on it
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass


@pytest.fixture
def colab(tmp_path):
    fake = FakeColab(tmp_path)
    storage = SecretStorage((tmp_path / "bucket").as_uri(), auto_mkdir=True)
    content = tmp_path / "content"

    class FakeColabProvider(ColabProvider):
        name = "colab-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "colab", storage=storage, cli=fake, workdir=str(content), **options)

    register_provider("colab-fake", FakeColabProvider)
    yield fake
    for session in list(fake.sessions):
        fake.stop(session)


def test_no_units_means_no_offers(colab):
    colab.balance = 0
    plan = nc.plan(provider="colab-fake", timeout=600)
    assert not plan.candidates
    assert "no compute units: Colab's terms do not allow workers on free runtimes" in plan.explain()
    colab.balance, colab.usage_error = 50, "not signed in"
    get_provider("colab-fake")._balance = None  # the balance is cached for a minute
    assert "could not read the compute unit balance (not signed in)" in nc.plan(provider="colab-fake").explain()


def test_balance_must_cover_the_full_timeout_even_when_paying_is_allowed(colab):
    colab.balance = 1.0
    nc.configure(free_only=False)
    plan = nc.plan(provider="colab-fake", gpu=1, timeout=3600)  # a T4 hour needs 1.5 units
    assert "colab-fake/t4: colab_compute_units: job may need 0.15 USD of credit but 0.10 left" in plan.explain()
    assert all(c.offer.name != "t4" for c in plan.candidates)
    plan = nc.plan(provider="colab-fake", gpu=1, timeout=1800)
    assert plan.candidates[0].offer.name == "t4" and plan.candidates[0].quota.name == "colab_compute_units"


def test_units_are_credits_under_free_only(colab):
    plan = nc.plan(provider="colab-fake", timeout=1800)
    assert [c.offer.name for c in plan.candidates][:1] == ["cpu"]
    (quota,) = nc.quotas("colab-fake")
    assert quota.limit == pytest.approx(5.0) and quota.used == 0  # 50 units at $0.10


def test_end_to_end_with_secret_and_stop(colab, tmp_path):
    nc.configure(provider="colab-fake")
    call = square.spawn(7)
    assert call.get(timeout=120) == 49
    assert "squaring 7" in call.logs()
    assert colab.stopped == [call.handle.provider_job_id] and not colab.sessions
    assert read_secret.remote() == SECRET
    assert all(SECRET not in code for code in colab.codes)  # executed code lands in the CLI's history
    assert any(SECRET in text for text in colab.uploads)
    assert not list((tmp_path / "content").glob("*/secrets.json"))
    assert not list((get_provider("colab-fake").root / "secrets").glob("*"))  # local copy removed after upload


def test_observed_rate_replaces_a_lower_estimate(colab):
    nc.configure(provider="colab-fake")
    assert on_t4.remote() == "t4"
    provider = get_provider("colab-fake")
    assert provider.units_per_hour("t4") == 2.5  # Colab reported 2.5/h; the default is 1.5
    plan = nc.plan(provider="colab-fake", gpu=1, timeout=3600)
    assert plan.candidates[0].hourly_cost == pytest.approx(0.25)


def test_runtime_the_plan_cannot_allocate(colab):
    colab.denied.add("H100")
    nc.configure(provider="colab-fake")
    with pytest.raises(InfrastructureError, match="will not allocate H100"):
        on_h100.remote()
    assert "cannot allocate H100" in nc.plan(provider="colab-fake", gpu="H100").explain()
    assert not colab.sessions


def test_submit_rechecks_the_balance(colab):
    nc.configure(provider="colab-fake")
    provider = get_provider("colab-fake")
    (offer,) = [o for o in asyncio.run(provider.offers()) if o.name == "t4"]
    colab.balance = 0.5  # spent elsewhere since the plan
    from neocompute.core.workload import Workload

    workload = Workload(name="w", command=["true"])
    with pytest.raises(InfrastructureError, match="do not cover this job"):
        asyncio.run(provider.submit(workload, "job-0123", offer))
    assert not colab.sessions


def test_lost_runtime_is_an_infrastructure_failure(colab, tmp_path):
    nc.configure(providers={"colab-fake": {}})
    provider = get_provider("colab-fake")
    provider._write_state("job-lost", session="nc-lost", rate=1.5, timeout=600, started_at=time.time())
    handle = JobHandle(job_id="job-lost", provider="colab-fake", provider_job_id="nc-lost", data={"prefix": "jobs/job-lost", "runtime": "t4"})
    status = asyncio.run(provider.status(handle))
    assert status.state is JobState.FAILED and status.failure is FailureKind.INFRASTRUCTURE
    assert provider._committed_units("x") == 0  # a finished job holds no units


def test_timeout_exit_codes(colab):
    provider = get_provider("colab-fake")
    colab.sessions["nc-t"] = {"gpu": None, "pids": []}
    handle = JobHandle(job_id="job-t", provider="colab-fake", provider_job_id="nc-t", data={"prefix": "jobs/job-t", "runtime": "cpu"})
    status = asyncio.run(provider._finish(handle, {"started_at": time.time() - 5}, 124, None))
    assert status.failure is FailureKind.TIMEOUT and colab.stopped == ["nc-t"]
    assert asyncio.run(provider.status(handle)).failure is FailureKind.TIMEOUT  # remembered


def test_cancel_stops_the_runtime(colab):
    nc.configure(provider="colab-fake")

    @app.function(timeout=1800)
    def slow():
        import time

        time.sleep(60)

    call = slow.spawn()
    call.cancel()
    with pytest.raises(nc.JobCancelledError):
        call.get(timeout=30)
    assert call.handle.provider_job_id in colab.stopped and not colab.sessions


def test_config_validation(tmp_path):
    with pytest.raises(ConfigError, match="positive"):
        ColabProvider(tmp_path, units_per_hour={"t4": 0})
    with pytest.raises(ConfigError, match="Unknown Colab runtimes"):
        ColabProvider(tmp_path, runtimes=["tpu"])


def test_run_script_records_exit_code():
    script = run_script(600, "3.12")
    assert "timeout --signal=TERM --kill-after=30 600" in script
    assert "--python 3.12 python bootstrap.py" in script and "mv exit_code.tmp exit_code" in script
    assert "--python 3.12 --with 'pkg>=1' python bootstrap.py" in run_script(600, "3.12", ["pkg>=1"])


# The CLI wrapper, against a stand-in `colab` binary


def test_parse_usage_matches_the_cli_format():
    text = "Current balance: 87.25 compute units\nUsage rate: 1.76/hr\nActive assignments: 1\n"
    assert parse_usage("[colab] update available\n" + text) == {"balance": 87.25, "rate": 1.76, "assignments": 1}
    with pytest.raises(InfrastructureError):
        parse_usage("[colab] Warning: failed to fetch compute-unit info: 401")


def test_cli_wrapper(tmp_path):
    log = tmp_path / "calls"
    binary = tmp_path / "colab"
    _exe(
        binary,
        f"""#!/bin/sh
echo "$@" >> {log}
for last; do :; done
case "$*" in
  *" usage") echo "Current balance: 3.00 compute units"; echo "Usage rate: 0.00/hr"; echo "Active assignments: 0";;
  *"new -s denied --gpu H100") echo "[colab] Backend rejected accelerator 'H100'. You may not have quota" >&2; exit 1;;
  *" new "*) echo "[colab] Session READY.";;
  *"exec -s gone"*) echo "[colab] Session 'gone' appears to be lost (404/401). Cleaning up."; exit 1;;
  *" exec "*) cat > /dev/null; echo "{MARKER}{{\\"ok\\": true}}";;
  *" stop "*) echo "[colab] Session terminated.";;
esac
""",
    )
    cli = ColabCli(str(binary), tmp_path / "cli" / "sessions.json", auth="adc")
    assert cli.usage()["balance"] == 3.0
    cli.new("s1", "T4")
    with pytest.raises(NotEntitledError):
        cli.new("denied", "H100")
    assert cli.execute("s1", "print(1)") == {"ok": True}
    with pytest.raises(SessionLostError):
        cli.execute("gone", "print(1)")
    cli.stop("s1")
    calls = log.read_text().splitlines()
    config = str(tmp_path / "cli" / "sessions.json")
    assert calls[0] == f"--config {config} --auth=adc usage"
    assert calls[1] == f"--config {config} --auth=adc new -s s1 --gpu T4"
    assert calls[3] == f"--config {config} --auth=adc exec -s s1 --timeout 60"


def test_volumes_on_a_provider_without_storage(colab, tmp_path):
    nc.configure(provider="colab-fake")

    def make(dest):
        (dest / "rows.txt").write_text("a\nb")

    @app.function(timeout=1800, volumes={"/data": nc.Volume("rows", source=make)})
    def count():
        return len(nc.resolve_path("/data/rows.txt").read_text().split())

    assert count.remote() == 2  # built inside the job, from the bundle

    @app.function(timeout=1800, volumes={"/runs": nc.Volume("runs")})
    def write():
        return 1

    with pytest.raises(nc.UnsupportedCapabilityError, match="cannot keep writable volume"):
        write.remote()

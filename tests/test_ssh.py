"""The SSH provider against a fake machine.

The fake runs each command the provider sends with ``sh`` on this machine,
with HOME set to a temporary directory standing in for the remote home, and
``python`` set to this interpreter so no ``uv`` is installed.
"""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import neocompute as nc
import contract
from neocompute import credentials as lg
from neocompute.core.job import JobState
from neocompute.core.resources import ResourceSpec
from neocompute.core.workload import ImageSpec, python_function_workload
from neocompute.errors import InfrastructureError
from neocompute.providers import get_provider, provider_availability, register_provider
from neocompute.providers.ssh import SshProvider, SshTarget, make_ssh_runner, parse_probe
from neocompute.runtime import serialization
from neocompute.runtime.worker import RESULT_FILE

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake machine runs POSIX shell commands")

app = nc.App("ssh-tests")


class Boom(Exception):
    pass


@app.function(timeout=600)
def square(x):
    print(f"squaring {x}")
    return x * x


@app.function(timeout=600)
def explode():
    raise Boom("kaboom")


@app.function(timeout=600)
def sleepy():
    time.sleep(60)


@app.function(timeout=600, volumes={"/data": nc.Volume("ssh-counter")})
def bump():
    path = nc.resolve_path("/data/counter")
    n = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(n))
    return n


@pytest.fixture(autouse=True)
def no_ssh_env(monkeypatch):
    for var in ("NEOCOMPUTE_SSH_HOST", "NEOCOMPUTE_SSH_USER", "NEOCOMPUTE_SSH_PORT", "NEOCOMPUTE_SSH_PASSWORD", "NEOCOMPUTE_SSH_KEY"):
        monkeypatch.delenv(var, raising=False)


def fake_machine(home: Path):
    calls: list[str] = []
    home.mkdir(parents=True, exist_ok=True)

    def run(command, input=None, timeout=60):
        calls.append(command)
        env = {**os.environ, "HOME": str(home)}
        proc = subprocess.run(["sh", "-c", command], input=input or b"", capture_output=True, env=env, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr.decode(errors="replace")

    run.calls = calls
    return run


@pytest.fixture
def machine(tmp_path, remote_home):
    ssh = fake_machine(tmp_path / "remote-home")

    class FakeSshProvider(SshProvider):
        name = "ssh-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "ssh", host="me@box", python=sys.executable, ssh=ssh, **options)

    register_provider("ssh-fake", FakeSshProvider)
    nc.configure(provider="ssh-fake")
    ssh.home = tmp_path / "remote-home"
    return ssh


def test_offers_are_free_and_describe_the_machine(machine):
    offers = nc.plan(provider="ssh-fake").candidates
    assert offers and offers[0].hourly_cost == 0 and offers[0].offer.name == "box"
    assert offers[0].offer.cpu and offers[0].offer.cpu >= 1


def test_round_trip_logs_and_errors(machine):
    call = square.spawn(7)
    assert call.get(timeout=60) == 49
    assert "squaring 7" in call.logs()
    job_dir = machine.home / ".neocompute-ssh" / "jobs" / call.handle.job_id
    assert (job_dir / "job.py").exists() and not (job_dir / "env.sh").exists()  # secrets file removed at start
    with pytest.raises(Boom, match="kaboom"):
        explode.remote()


def _read_secret():
    return os.environ.get("MY_SECRET")


def test_secrets_reach_the_job_but_not_the_command_line(machine):
    provider = get_provider("ssh-fake")
    workload = python_function_workload(
        name="secret", fn=_read_secret, args=(), kwargs={}, resources=ResourceSpec(timeout=60),
        image=ImageSpec(), secrets={"MY_SECRET": "s3cr3t"},
    )  # fmt: skip

    async def go():
        offer = (await provider.offers())[0]
        handle = await provider.submit(workload, "job-secret", offer)
        status = await provider.wait(handle, timeout=60, poll_interval=0.2)
        return status, await provider.fetch_outputs(handle, [RESULT_FILE])

    status, outputs = asyncio.run(go())
    assert status.state == JobState.SUCCEEDED, status
    result = serialization.loads(outputs[RESULT_FILE])
    assert result["ok"] and result["value"] == "s3cr3t", result
    assert not any("s3cr3t" in c for c in machine.calls)


def test_cancel_stops_the_job(machine):
    call = sleepy.spawn()
    provider = get_provider("ssh-fake")
    deadline = time.time() + 30
    while (job := machine.home / ".neocompute-ssh" / "jobs" / call.handle.job_id / "pid").exists() is False and time.time() < deadline:
        time.sleep(0.1)
    call.cancel()

    status = asyncio.run(provider.status(call.handle))
    assert status.state == JobState.CANCELLED
    pid = int(job.read_text())
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("job process still running after cancel")


def test_writable_volume_lives_in_the_home(machine, remote_home):
    assert bump.remote() == 1
    assert bump.remote() == 2
    assert (remote_home / "volumes" / "ssh-counter").exists()
    assert not (machine.home / ".neocompute-ssh" / "store" / "volumes").exists()


def test_unreachable_machine_is_reported(tmp_path):
    def down(command, input=None, timeout=60):
        return 255, b"", "ssh: connect to host box port 22: Connection refused"

    provider = SshProvider(tmp_path, host="box", ssh=down)

    with pytest.raises(InfrastructureError, match="Connection refused"):
        asyncio.run(provider.offers())


def test_probe_parsing_finds_gpus():
    m = parse_probe("home=/home/me\nos=Linux\ncpus=16\nmem_kb=65536000\ngpu=NVIDIA GeForce RTX 3090, 24576\ngpu=NVIDIA GeForce RTX 3090, 24576\n")
    assert m.home == "/home/me" and m.cpus == 16 and m.memory_gb == 62.5
    assert m.gpus == (("NVIDIA GeForce RTX 3090", 24.0), ("NVIDIA GeForce RTX 3090", 24.0))
    with pytest.raises(InfrastructureError):
        parse_probe("Permission denied")


def test_target_parsing():
    assert SshTarget.parse({"host": "me@10.0.0.5:2222"}) == SshTarget("10.0.0.5", "me", 2222)
    assert SshTarget.parse({"host": "gpu-box", "user": "ann", "port": "22"}) == SshTarget("gpu-box", "ann", 22)
    assert SshTarget.parse({"host": "fe80::1"}).host == "fe80::1"  # IPv6 is not split


def test_availability_needs_a_host(monkeypatch):
    assert "no host" in provider_availability("ssh")
    monkeypatch.setenv("NEOCOMPUTE_SSH_HOST", "box")
    assert provider_availability("ssh") is None


def test_login_saves_host_and_optional_password():
    result = lg.login("ssh", host="me@box", user="", password="")
    assert "your SSH keys" in result.message
    assert lg.stored_credentials("ssh") == {"host": "me@box"}
    assert lg.logged_in("ssh") == "neocompute credentials file"
    assert provider_availability("ssh") is None
    lg.login("ssh", host="box", user="me", password="pw")
    stored = Path(result.saved_to)
    assert lg.stored_credentials("ssh") == {"host": "box", "user": "me", "password": "pw"}
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    with pytest.raises(ValueError):
        lg.login("ssh", password="pw")  # host is required


def test_password_goes_through_askpass_not_argv(tmp_path):
    fake_ssh = tmp_path / "ssh"
    argv_log = tmp_path / "argv"
    fake_ssh.write_text(f'#!/bin/sh\necho "$@" > {argv_log}\n"$SSH_ASKPASS"\n')
    fake_ssh.chmod(0o755)
    target = SshTarget("box", "me", None, password="hunter2")
    run = make_ssh_runner(target, tmp_path / "askpass.sh", str(fake_ssh), multiplex=False)
    code, out, _ = run("true")
    assert code == 0 and out.decode().strip() == "hunter2"
    assert "hunter2" not in argv_log.read_text() and "hunter2" not in (tmp_path / "askpass.sh").read_text()
    assert "BatchMode=yes" not in argv_log.read_text()


def test_key_login_never_prompts(tmp_path):
    fake_ssh = tmp_path / "ssh"
    argv_log = tmp_path / "argv"
    fake_ssh.write_text(f'#!/bin/sh\necho "$@" > {argv_log}\n')
    fake_ssh.chmod(0o755)
    run = make_ssh_runner(SshTarget("box", key_file="~/.ssh/id_x"), tmp_path / "askpass.sh", str(fake_ssh), multiplex=False)
    run("true")
    args = argv_log.read_text()
    assert "BatchMode=yes" in args and "-i" in args and args.rstrip().endswith("-- box true")


def test_uv_installs_requirements_instead_of_pip(tmp_path):
    """uv-managed Pythons refuse `pip install` (PEP 668), so requirements go to `uv run --with`."""
    provider = SshProvider(tmp_path, host="box", ssh=lambda *a, **k: (0, b"", ""))
    command = provider._launch_command("/home/me/.neocompute-ssh/jobs/j", "3.12", 600, ["cloudpickle==3.1.3", "fsspec"])
    assert "--python 3.12 --with cloudpickle==3.1.3 --with fsspec python job.py" in command


def test_meets_the_contract(machine):
    contract.check("ssh-fake")

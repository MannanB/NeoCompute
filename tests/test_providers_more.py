"""Lightning AI and Thunder Compute adapters against fakes.

The fakes run the real generated commands as local processes: Lightning's
``timeout ... python -c <bootstrap>`` and Thunder's ``nohup`` launch line
(with ``uv`` and ``sudo`` replaced by small shims).
"""

from __future__ import annotations

import asyncio
import os
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import neocompute as nc
import contract
from neocompute.core.job import FailureKind, JobHandle, JobState
from neocompute.providers import get_provider, register_provider
from neocompute.providers.lightning import LightningProvider
from neocompute.providers.thunder import ThunderProvider
from neocompute.storage import Storage

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the Lightning and Thunder fakes run POSIX shell scripts")

app = nc.App("more")


class Boom(Exception):
    pass


@app.function(timeout=600)
def square(x):
    print(f"squaring {x}")
    return x * x


@app.function(timeout=600)
def explode():
    raise Boom("kaboom")


_procs: list[subprocess.Popen] = []


@pytest.fixture(autouse=True)
def reap():
    yield
    while _procs:
        proc = _procs.pop()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def shims(tmp_path):
    """``python``, ``timeout`` and ``sudo`` stand-ins for what a Linux machine has."""
    bin_dir = tmp_path / "shims"
    bin_dir.mkdir()
    _exe(bin_dir / "python", f'#!/bin/sh\nexec "{sys.executable}" -I "$@"\n')
    _exe(
        bin_dir / "timeout",
        "#!/bin/sh\nwhile [ $# -gt 0 ]; do case \"$1\" in --*) shift;; *) break;; esac; done\nshift\nexec \"$@\"\n",
    )
    _exe(bin_dir / "sudo", "#!/bin/sh\nexit 0\n")
    return bin_dir


def _env(shims: Path, extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("NEOCOMPUTE") and k != "PYTHONPATH"}
    env["PATH"] = f"{shims}{os.pathsep}{env.get('PATH', '')}"
    return {**env, **extra}


@pytest.fixture
def storage(tmp_path):
    return Storage((tmp_path / "bucket").as_uri(), auto_mkdir=True)


# Lightning


class FakeLightning:
    """The parts of ``lightning_sdk`` the adapter uses."""

    def __init__(self, workdir: Path, shims: Path, prices: dict[str, float]):
        self.workdir, self.shims, self.prices = workdir, shims, prices
        self.jobs: dict[str, dict] = {}
        self.interruptible: dict[str, bool] = {}
        self.Machine = SimpleNamespace(
            CPU=SimpleNamespace(slug="cpu-4"),
            T4=SimpleNamespace(slug="lit-t4-1"),
            L4=SimpleNamespace(slug="lit-l4-1"),
            L40S=SimpleNamespace(slug="lit-l40s-1"),
            A100=SimpleNamespace(slug="lit-a100-1"),
            H100=SimpleNamespace(slug="lit-h100-1"),
        )
        sdk = self

        class Teamspace:
            def __init__(self, name=None):
                self.name = name

            def list_machines(self):
                return [
                    SimpleNamespace(name=slug, slug=slug, family=None, instance_type=None, cost=cost, interruptible_cost=cost / 3)
                    for slug, cost in sdk.prices.items()
                ]

        class Job:
            def __init__(self, name, teamspace=None):
                self._job = sdk.jobs[name]

            @classmethod
            def run(cls, *, name, machine, command, image, teamspace, env, interruptible, max_run_attempts, tags):
                assert image.startswith("python:") and max_run_attempts == 1
                log = sdk.workdir / f"{name}.log"
                with open(log, "wb") as out:
                    proc = subprocess.Popen(
                        ["sh", "-c", command], env=_env(sdk.shims, env), stdout=out, stderr=subprocess.STDOUT, start_new_session=True
                    )
                _procs.append(proc)
                sdk.interruptible[name] = interruptible
                sdk.jobs[name] = {"proc": proc, "log": log, "machine": machine, "env": env, "started": datetime.now(timezone.utc), "stopped": None, "deleted": False}
                return SimpleNamespace(id=f"id-{name}")

            @property
            def status(self):
                code = self._job["proc"].poll()
                if self._job["stopped"] is True:
                    value = "Stopped"
                elif code is None:
                    value = "Running"
                else:
                    value = "Completed" if code == 0 else "Failed"
                return SimpleNamespace(value=value)

            @property
            def started_at(self):
                return self._job["started"]

            @property
            def stopped_at(self):
                return None if self._job["proc"].poll() is None else datetime.now(timezone.utc)

            @property
            def logs(self):
                return self._job["log"].read_text()

            def stop(self):
                self._job["stopped"] = True
                self._job["proc"].kill()
                self._job["proc"].wait()

            def delete(self):
                self._job["deleted"] = True

        self.Teamspace, self.Job = Teamspace, Job


@pytest.fixture
def lightning(tmp_path, shims, storage, remote_home):
    sdk = FakeLightning(tmp_path, shims, {"cpu-4": 0.10, "lit-t4-1": 0.68})

    class FakeLightningProvider(LightningProvider):
        name = "lightning-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "lightning", storage=storage, sdk=sdk, **options)

    register_provider("lightning-fake", FakeLightningProvider)
    return sdk


def test_lightning_offers_use_live_prices(lightning):
    plan = nc.plan(provider="lightning-fake")
    assert not plan.candidates and "lightning-fake/CPU: costs $0.100/h (free_only is on)" in plan.explain()
    assert "lightning-fake/L4: cost unknown" in plan.explain()  # not listed by the teamspace

    nc.configure(providers={"lightning-fake": {"monthly_credits_usd": 15}})
    plan = nc.plan(provider="lightning-fake", gpu=1, timeout=3600)
    assert [c.offer.name for c in plan.candidates] == ["T4"]
    assert plan.candidates[0].hourly_cost == pytest.approx(0.68)


def test_lightning_needs_remote_storage(tmp_path):
    class NoStorage(LightningProvider):
        name = "lightning-nostore"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "l", sdk=FakeLightning(tmp_path, tmp_path, {}))

    register_provider("lightning-nostore", NoStorage)
    assert "needs a home" in nc.plan(provider="lightning-nostore").explain()


def test_lightning_end_to_end(lightning):
    nc.configure(provider="lightning-fake", providers={"lightning-fake": {"monthly_credits_usd": 15}})
    call = square.spawn(7)
    assert call.get(timeout=120) == 49
    job = lightning.jobs[f"neocompute-{call.job_id}"]
    assert job["machine"].slug == "cpu-4" and job["env"]["PYTHONUNBUFFERED"] == "1"
    assert "squaring 7" in call.logs()
    with pytest.raises(Boom, match="kaboom"):
        explode.remote()
    asyncio.run(get_provider("lightning-fake").cleanup(call.handle))
    assert job["deleted"]


def test_lightning_cancel_and_status_mapping(lightning, tmp_path):
    nc.configure(provider="lightning-fake", providers={"lightning-fake": {"monthly_credits_usd": 15}})

    @app.function(timeout=600)
    def slow():
        time.sleep(60)

    call = slow.spawn()
    time.sleep(0.5)
    call.cancel()
    with pytest.raises(nc.JobCancelledError):
        call.get(timeout=30)

    provider = get_provider("lightning-fake")
    name = "neocompute-job-x"
    lightning.jobs[name] = {
        "proc": SimpleNamespace(poll=lambda: 1),
        "log": tmp_path / "x.log",
        "started": datetime.now(timezone.utc) - timedelta(seconds=700),
        "stopped": None,
    }
    handle = JobHandle(job_id="job-x", provider="lightning-fake", provider_job_id="id", data={"name": name, "timeout": 600})
    status = asyncio.run(provider.status(handle))
    assert status.state is JobState.FAILED and status.failure is FailureKind.TIMEOUT
    handle.data["timeout"] = 3600
    assert asyncio.run(provider.status(handle)).failure is FailureKind.INFRASTRUCTURE
    lightning.jobs[name]["stopped"] = True  # stopped by someone else: e.g. reclaimed
    assert asyncio.run(provider.status(handle)).failure is FailureKind.INFRASTRUCTURE


# Thunder


class FakeThunderApi:
    def __init__(self):
        self.instances: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.created: list[dict] = []

    def list_instances(self):
        for identifier, info in self.instances.items():  # boots on the first poll
            if info["status"] == "STARTING":
                info["status"] = "PENDING_BOOT"
            elif info["status"] == "PENDING_BOOT":
                info.update(status="RUNNING", ip=f"10.0.0.{int(identifier) + 1}")
        return {k: dict(v) for k, v in self.instances.items()}

    def create_instance(self, **spec):
        identifier = str(len(self.created))
        self.created.append(spec)
        self.instances[identifier] = {"status": "STARTING", "ip": None, "uuid": f"u{identifier}"}
        return {"identifier": identifier, "uuid": f"u{identifier}", "key": "-----FAKE KEY-----"}

    def delete_instance(self, identifier):
        self.deleted.append(identifier)
        self.instances.pop(identifier, None)


def fake_ssh(home: Path, shims: Path):
    """Run the command as if on the instance: a fresh HOME per instance (by IP) with a ``uv`` stand-in."""
    calls = []

    def run(host, key_file, command, timeout):
        assert key_file.read_text() == "-----FAKE KEY-----"
        calls.append(command)
        instance_home = home / host
        uv = instance_home / ".local" / "bin" / "uv"
        if not uv.exists():
            uv.parent.mkdir(parents=True)
            _exe(uv, '#!/bin/sh\nwhile [ "$1" != python ]; do shift; done\nshift\nexec python "$@"\n')  # skip `run --no-project --python X [--with R ...] python`
        env = _env(shims, {"HOME": str(instance_home)})
        proc = subprocess.run(["sh", "-c", command], env=env, capture_output=True, timeout=timeout)
        return proc.returncode, (proc.stdout + proc.stderr).decode()

    run.calls = calls
    return run


@pytest.fixture
def thunder(tmp_path, shims, storage, remote_home):
    api = FakeThunderApi()
    ssh = fake_ssh(tmp_path / "home", shims)

    class FakeThunderProvider(ThunderProvider):
        name = "thunder-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "thunder", storage=storage, api=api, ssh=ssh, **options)

    register_provider("thunder-fake", FakeThunderProvider)
    return SimpleNamespace(api=api, ssh=ssh)


def test_thunder_offers_need_prices_and_are_paid(thunder):
    assert "no providers returned offers" in nc.plan(provider="thunder-fake").explain()
    nc.configure(providers={"thunder-fake": {"prices": {"t4": 0.27}}})
    plan = nc.plan(provider="thunder-fake", gpu=1)
    assert not plan.candidates and "thunder-fake/t4: costs $0.270/h (free_only is on)" in plan.explain()


def test_thunder_end_to_end_deletes_instance(thunder):
    nc.configure(provider="thunder-fake", free_only=False, providers={"thunder-fake": {"prices": {"t4": 0.27, "h100": 2.5}}})
    call = square.spawn(6)
    assert call.get(timeout=60) == 36
    assert thunder.api.created[0]["gpu_type"] == "t4" and thunder.api.deleted == [call.handle.provider_job_id]
    assert any("nohup" in c for c in thunder.ssh.calls)
    assert "squaring 6" in call.logs()  # kept after the instance is gone
    with pytest.raises(Boom):
        explode.remote()
    assert not thunder.api.instances  # every instance deleted


def test_thunder_cancel_deletes_instance(thunder):
    nc.configure(provider="thunder-fake", free_only=False, providers={"thunder-fake": {"prices": {"t4": 0.27}}})

    @app.function(timeout=600)
    def slow():
        time.sleep(3)

    call = slow.spawn()
    call.cancel()
    with pytest.raises(nc.JobCancelledError):
        call.get(timeout=30)
    assert thunder.api.deleted == [call.handle.provider_job_id]


def test_thunder_timeout_exit_code(thunder, tmp_path):
    provider = get_provider("thunder-fake")
    handle = JobHandle(job_id="job-t", provider="thunder-fake", provider_job_id="9", data={"prefix": "jobs/job-t"})
    status = asyncio.run(provider.finish(handle, {"started_at": time.time() - 5}, 124, None))
    assert status.failure is FailureKind.TIMEOUT
    assert asyncio.run(provider.status(handle)).failure is FailureKind.TIMEOUT  # remembered


def test_thunder_rejects_free_prices(tmp_path):
    from neocompute.errors import ConfigError

    with pytest.raises(ConfigError, match="positive"):
        ThunderProvider(tmp_path, prices={"t4": 0})


def test_lightning_meets_the_contract(lightning):
    nc.configure(providers={"lightning-fake": {"monthly_credits_usd": 15}})
    contract.check("lightning-fake")


def test_thunder_meets_the_contract(thunder):
    nc.configure(free_only=False, providers={"thunder-fake": {"prices": {"t4": 0.27, "h100": 2.5}}})
    contract.check("thunder-fake")


def test_lightning_spot_offers(lightning):
    offers = {o.name: o for o in asyncio.run(get_provider("lightning-fake").offers())}
    assert offers["spot/T4"].spot and offers["spot/T4"].price_per_hour == pytest.approx(0.68 / 3)
    assert "spot/L4" not in offers  # not listed by the teamspace


def test_lightning_spot_contract(lightning):
    def preempt(handle):
        job = lightning.jobs[handle.data["name"]]
        assert lightning.interruptible[handle.data["name"]]
        os.killpg(job["proc"].pid, signal.SIGTERM)  # an eviction signals every process, not just the shell
        job["proc"].wait(timeout=60)
        job["stopped"] = True  # evicted: Stopped, though nobody asked

    nc.configure(free_only=False)
    contract.check_spot("lightning-fake", preempt)

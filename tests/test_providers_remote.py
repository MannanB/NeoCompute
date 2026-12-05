"""Provider adapters against fake SDK clients.

The fake Hugging Face and Kaggle clients run the real generated bootstrap
script as a local subprocess, so these tests cover everything from the SDK
boundary inward: offers, submission, the bundle, storage, the worker,
results and status mapping. Modal's SDK is patched at the call level.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import neocompute as nc
from neocompute.core.job import FailureKind, JobHandle, JobState
from neocompute.core.resources import GPU, ResourceSpec
from neocompute.core.workload import ImageSpec, python_function_workload
from neocompute.errors import UnsupportedCapabilityError
from neocompute.providers import register_provider
from neocompute.providers.huggingface import HuggingFaceProvider
from neocompute.providers.kaggle import KaggleProvider
from neocompute.providers.modal import ModalProvider
from neocompute.storage import Storage

HOST_PY = f"{sys.version_info.major}.{sys.version_info.minor}"

app = nc.App("remote")


class Boom(Exception):
    pass


@app.function(timeout=600)
def square(x):
    print(f"squaring {x}")
    return x * x


@app.function(timeout=600)
def explode():
    raise Boom("kaboom")


def _env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("NEOCOMPUTE")}
    env.pop("PYTHONPATH", None)
    return env


_procs = []


def _run_script(script_or_cmd, log_path, extra_env=None):
    if isinstance(script_or_cmd, str):  # a file, not -c: Linux caps one argument at 128 KB
        script_file = Path(log_path).with_suffix(".script.py")
        script_file.write_text(script_or_cmd)
        script_or_cmd = [sys.executable, "-I", str(script_file)]
    cmd = script_or_cmd
    with open(log_path, "wb") as log:  # the child keeps its own copy of the descriptor
        proc = subprocess.Popen(cmd, env={**_env(), **(extra_env or {})}, stdout=log, stderr=subprocess.STDOUT)
    _procs.append(proc)
    return proc


@pytest.fixture(autouse=True)
def reap_fake_jobs():
    yield
    while _procs:
        proc = _procs.pop()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


# Hugging Face


def hw(name, cpu, ram, per_minute, gpu=None):
    acc = SimpleNamespace(model=gpu[0], quantity=str(gpu[1]), vram=f"{gpu[2]} GB", type="gpu", manufacturer="Nvidia") if gpu else None
    return SimpleNamespace(name=name, cpu=cpu, ram=ram, accelerator=acc, unit_cost_usd=per_minute, unit_label="minute")


class FakeHfApi:
    def __init__(self, workdir):
        self.workdir = Path(workdir)
        self.jobs = {}

    def whoami(self):
        return {"name": "tester"}

    def list_jobs_hardware(self):
        return [
            hw("cpu-basic", "2 vCPU", "16 GB", 0.000167),
            hw("t4-small", "4 vCPU", "15 GB", 0.006667, ("T4", 1, 16)),
            hw("a10g-largex2", "24 vCPU", "92 GB", 0.05, ("A10G", 2, 48)),
        ]

    def run_job(self, *, image, command, env, secrets, flavor, timeout, labels, namespace):
        assert command[0] == "python" and image.startswith("python:")
        job_id = f"hf{len(self.jobs)}"
        log = self.workdir / f"{job_id}.log"
        proc = _run_script([sys.executable, "-I", *command[1:]], log, {**env, **secrets})
        self.jobs[job_id] = {"proc": proc, "log": log, "flavor": flavor, "timeout": timeout, "labels": labels, "started": time.time(), "cancelled": False}
        return SimpleNamespace(id=job_id, url=f"https://hf.example/jobs/{job_id}")

    def inspect_job(self, *, job_id, namespace=None):
        job = self.jobs[job_id]
        code = job["proc"].poll()
        stage = "RUNNING" if code is None else ("CANCELED" if job["cancelled"] else "COMPLETED" if code == 0 else "ERROR")
        running = int(time.time() - job["started"])
        return SimpleNamespace(status=SimpleNamespace(stage=stage, message=None), durations=SimpleNamespace(running_secs=running))

    def fetch_job_logs(self, *, job_id, namespace=None):
        return self.jobs[job_id]["log"].read_text().splitlines()

    def cancel_job(self, *, job_id, namespace=None):
        self.jobs[job_id]["cancelled"] = True
        self.jobs[job_id]["proc"].kill()
        self.jobs[job_id]["proc"].wait()


@pytest.fixture
def hf(tmp_path):
    api = FakeHfApi(tmp_path)
    storage = Storage((tmp_path / "bucket").as_uri(), auto_mkdir=True)
    store = Storage((tmp_path / "hf-store").as_uri(), auto_mkdir=True)

    class FakeHF(HuggingFaceProvider):
        name = "hf-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "hf", storage=storage, store_storage=store, api=api, **options)

    register_provider("hf-fake", FakeHF)
    return api


def test_hf_offers_are_paid_unless_credits_configured(hf):
    nc.configure(provider="hf-fake")
    plan = nc.plan(provider="hf-fake")
    assert not plan.candidates and "cpu-basic: costs $0.010/h (free_only is on)" in plan.explain()

    nc.configure(providers={"hf-fake": {"monthly_credits_usd": 2.0}})
    plan = nc.plan(provider="hf-fake", gpu=GPU(min_vram=20), timeout=1800)
    assert [c.offer.name for c in plan.candidates] == ["a10g-largex2"]
    assert plan.candidates[0].offer.gpu.vram_gb == 24  # per GPU
    plan = nc.plan(provider="hf-fake", timeout=600)
    assert plan.candidates[0].offer.name == "cpu-basic"  # smallest sufficient hardware
    assert plan.candidates[0].hourly_cost == pytest.approx(0.01002)


def test_hf_end_to_end(hf, tmp_path):
    nc.configure(provider="hf-fake", providers={"hf-fake": {"monthly_credits_usd": 2.0}})
    call = square.spawn(9)
    assert call.get(timeout=120) == 81
    job = hf.jobs[call.handle.provider_job_id]
    assert job["flavor"] == "cpu-basic" and job["timeout"] == 600 and job["labels"] == {"neocompute-job": call.job_id}
    assert "squaring 9" in call.logs()
    with pytest.raises(Boom, match="kaboom"):
        explode.remote()
    (quota,) = nc.quotas("hf-fake")
    assert quota.source == "local" and 0 <= quota.used < 0.01 and quota.reserved == 0


def test_hf_cancel_and_cleanup(hf, tmp_path):
    nc.configure(provider="hf-fake", providers={"hf-fake": {"monthly_credits_usd": 2.0}})

    @app.function(timeout=600)
    def slow():
        time.sleep(60)

    call = slow.spawn()
    call.cancel()
    assert call.status().state is JobState.CANCELLED
    with pytest.raises(nc.JobCancelledError):
        call.get(timeout=10)
    provider = call._provider
    asyncio.run(provider.cleanup(call.handle))
    assert not (tmp_path / "bucket" / "jobs" / call.job_id).exists()


def test_hf_status_mapping(tmp_path):
    api = SimpleNamespace()
    provider = HuggingFaceProvider(tmp_path, api=api, storage=Storage("memory://x"))
    handle = JobHandle(job_id="j", provider="huggingface", provider_job_id="x", data={"timeout": 100, "prefix": "jobs/j"})

    def status_for(stage, message=None, running=10):
        api.inspect_job = lambda **_: SimpleNamespace(status=SimpleNamespace(stage=stage, message=message), durations=SimpleNamespace(running_secs=running))
        return asyncio.run(provider.status(handle))

    assert status_for("SCHEDULING").state is JobState.PENDING
    assert status_for("COMPLETED").state is JobState.SUCCEEDED
    assert status_for("ERROR").failure is FailureKind.INFRASTRUCTURE
    assert status_for("ERROR", "Job timed out").failure is FailureKind.TIMEOUT
    assert status_for("CANCELED", running=100).failure is FailureKind.TIMEOUT
    assert status_for("CANCELED", running=5).state is JobState.CANCELLED
    assert status_for("DELETED").failure is FailureKind.INFRASTRUCTURE
    assert status_for("COMPLETED", running=42).runtime_seconds == 42


# Kaggle


class FakeKaggleApi:
    def __init__(self, workdir):
        self.workdir = Path(workdir)
        self.kernels = {}

    def get_config_value(self, name):
        return "tester" if name == "username" else None

    def kernels_push(self, folder, timeout=None, acc=None, no_run=False):
        meta = json.loads(Path(folder, "kernel-metadata.json").read_text())
        script = Path(folder, meta["code_file"]).read_text()
        log = self.workdir / f"{meta['title']}.log"
        proc = _run_script(script, log)
        self.kernels[meta["id"]] = {"proc": proc, "meta": meta, "timeout": timeout, "acc": acc, "log": log, "started": time.time()}
        return SimpleNamespace(error=None, url=f"https://kaggle.example/{meta['id']}")

    def kernels_status(self, ref):
        code = self.kernels[ref]["proc"].poll()
        name = "RUNNING" if code is None else "COMPLETE" if code == 0 else "ERROR"
        return SimpleNamespace(status=SimpleNamespace(name=name), failure_message="" if code in (None, 0) else f"exit {code}")

    def kernels_output(self, ref, path, file_pattern=None, force=False, quiet=True):
        out = Path(self.output_dir, "result.pkl")
        if out.exists():
            shutil.copy(out, Path(path, "result.pkl"))
        return ([], "")

    def kernels_logs(self, ref):
        kernel = self.kernels[ref]
        # Like Kaggle: each entry's time is seconds since the kernel started.
        elapsed = (kernel.get("ended") or time.time()) - kernel["started"]
        if kernel["proc"].poll() is not None:
            kernel.setdefault("ended", time.time())
        return json.dumps([{"stream_name": "stdout", "time": round(elapsed, 3), "data": kernel["log"].read_text()}])

    def kernels_delete(self, ref, no_confirm=False):
        proc = self.kernels.pop(ref)["proc"]
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.fixture
def kaggle(tmp_path):
    api = FakeKaggleApi(tmp_path)
    api.output_dir = str(tmp_path / "kaggle-working")

    class FakeKaggle(KaggleProvider):
        name = "kaggle-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            defaults = dict(python_version=HOST_PY, output_dir=api.output_dir, work_dir=str(tmp_path / "kaggle-tmp"), api=api)
            return cls(**{**defaults, **options})

    register_provider("kaggle-fake", FakeKaggle)
    return api


def test_kaggle_end_to_end_cpu(kaggle):
    nc.configure(provider="kaggle-fake")
    call = square.spawn(12)
    assert call.get(timeout=120) == 144
    kernel = kaggle.kernels[call.handle.provider_job_id]
    meta = kernel["meta"]
    assert meta["id"] == f"tester/neocompute-{call.job_id}" and meta["title"] == f"neocompute-{call.job_id}"
    assert meta["is_private"] is True and meta["enable_gpu"] is False and kernel["acc"] is None
    assert kernel["timeout"] == "600"
    assert "squaring 12" in call.logs()


def test_kaggle_gpu_uses_weekly_quota(kaggle):
    nc.configure(provider="kaggle-fake", providers={"kaggle-fake": {"gpu_hours_per_week": 1.0}})

    @app.function(gpu=1, timeout=1800)
    def gpu_job():
        return "on gpu"

    call = gpu_job.spawn()
    kernel = kaggle.kernels[call.handle.provider_job_id]
    assert kernel["meta"]["enable_gpu"] is True and kernel["acc"] == "NvidiaTeslaT4"
    (quota,) = nc.quotas("kaggle-fake")
    assert quota.reserved == pytest.approx(0.5)
    assert call.get(timeout=120) == "on gpu"
    (quota,) = nc.quotas("kaggle-fake")
    assert quota.reserved == 0 and 0 < quota.used < 0.1

    @app.function(gpu=1, timeout=7200)
    def long_gpu_job():
        return 1

    with pytest.raises(nc.NoEligibleOfferError, match="GPU-hours"):
        long_gpu_job.spawn()


def test_kaggle_application_error(kaggle):
    nc.configure(provider="kaggle-fake")
    with pytest.raises(Boom):
        explode.remote()


def test_kaggle_limits(kaggle):
    nc.configure(provider="kaggle-fake")

    @app.function(image=nc.Image.python("3.9"))
    def old_python():
        return 1

    with pytest.raises(UnsupportedCapabilityError, match="Kaggle runs Python"):
        old_python.spawn()

    nc.configure(providers={"kaggle-fake": {"max_script_bytes": 1000}})
    with pytest.raises(nc.InfrastructureError, match="byte limit"):
        square.spawn(1)

    nc.configure(providers={})

    @app.function(timeout=600)
    def slow():
        time.sleep(30)

    call = slow.spawn()
    with pytest.raises(UnsupportedCapabilityError, match="cannot be cancelled"):
        call.cancel()
    asyncio.run(call._provider.cleanup(call.handle))
    assert call.handle.provider_job_id not in kaggle.kernels


# Modal


RATES = {
    "cpu_hour_cost": Decimal("0.0473"),
    "mem_gib_hour_cost": Decimal("0.008"),
    "gpu_hour_cost_t4": Decimal("0.54"),
    "gpu_hour_cost_h100": Decimal("4.29"),
    "gpu_hour_cost_mystery": Decimal("1"),
}


def modal_provider(tmp_path, **kw):
    provider = ModalProvider(tmp_path / "modal", **kw)
    provider._rates = (time.monotonic(), {k: float(v) for k, v in RATES.items()})
    return provider


def test_modal_offers_from_live_rates(tmp_path):
    offers = {o.name: o for o in asyncio.run(modal_provider(tmp_path).offers())}
    assert set(offers) == {"cpu", "T4", "T4:2", "T4:4", "T4:8", "H100", "H100:2", "H100:4", "H100:8"}
    assert offers["T4:2"].price_per_hour == pytest.approx(1.08) and offers["T4:2"].gpu.vram_gb == 16
    spec = ResourceSpec(cpu=2, memory_gb=8, timeout=3600)
    assert offers["T4"].hourly_cost(spec) == pytest.approx(0.54 + 2 * 0.0473 + 8 * 0.008)
    assert offers["cpu"].quota == "modal_credits"
    assert asyncio.run(modal_provider(tmp_path, monthly_credits_usd=0).offers())[0].quota is None


def test_modal_live_usage(tmp_path, monkeypatch):
    import modal

    def fake_workspace(summary):
        billing = SimpleNamespace(summary=SimpleNamespace(aio=lambda: asyncio.sleep(0, summary)))
        monkeypatch.setattr(modal.Workspace, "from_context", lambda **_: SimpleNamespace(billing=billing))

    fake_workspace(SimpleNamespace(metered_cost=Decimal("12.5"), billed_cost=Decimal("0"), adjustments={"Free Storage": Decimal("-0.5"), "Credits": Decimal("-12")}))
    assert asyncio.run(modal_provider(tmp_path).live_usage()) == {"modal_credits": pytest.approx(12.0)}
    # Already billed this month: the free credit is gone, whatever the metered figure.
    fake_workspace(SimpleNamespace(metered_cost=Decimal("31"), billed_cost=Decimal("1"), adjustments={"Credits": Decimal("-30")}))
    assert asyncio.run(modal_provider(tmp_path).live_usage())["modal_credits"] >= 30


def test_modal_billing_reports_credits_beyond_the_plan_credit(tmp_path, monkeypatch):
    import modal

    summary = SimpleNamespace(
        metered_cost=Decimal("100.96"), billed_cost=Decimal("0"),
        adjustments={"Credits": Decimal("-100.51"), "Free Storage": Decimal("-0.45"), "Plan Cost": Decimal("0")},
    )
    calls = []
    billing = SimpleNamespace(summary=SimpleNamespace(aio=lambda: calls.append(1) or asyncio.sleep(0, summary)))
    monkeypatch.setattr(modal.Workspace, "from_context", lambda **_: SimpleNamespace(billing=billing))
    provider = modal_provider(tmp_path)

    async def both():
        return await provider.billing(), await provider.live_usage()

    info, usage = asyncio.run(both())
    assert info == {"used_usd": pytest.approx(100.51), "credits_usd": pytest.approx(100.51), "billed_usd": 0.0}
    # The quota still counts only the plan credit, so free_only stays conservative.
    assert usage["modal_credits"] == pytest.approx(100.51)
    assert len(calls) == 1  # one billing fetch serves both


def test_modal_app_name_tracks_environment(tmp_path):
    provider = modal_provider(tmp_path)
    offers = {o.name: o for o in asyncio.run(provider.offers())}

    def workload(**image):
        return python_function_workload(name="w", fn=len, args=([],), kwargs={}, resources=ResourceSpec(), image=ImageSpec(**image))

    base = provider._app_name(workload(), offers["cpu"])
    assert base == provider._app_name(workload(), offers["cpu"]) and base.startswith("neocompute-")
    assert base != provider._app_name(workload(), offers["T4"])
    assert base != provider._app_name(workload(pip_packages=("numpy",)), offers["cpu"])


def test_modal_status_mapping(tmp_path, monkeypatch):
    import modal

    provider = modal_provider(tmp_path)
    outcome = {}

    async def get(timeout=None):
        if isinstance(outcome["value"], BaseException):
            raise outcome["value"]
        return outcome["value"]

    monkeypatch.setattr(modal.FunctionCall, "from_id", lambda call_id: SimpleNamespace(get=SimpleNamespace(aio=get)))

    def status(value, job="j"):
        outcome["value"] = value
        handle = JobHandle(job_id=job, provider="modal", provider_job_id="fc-1")
        return asyncio.run(provider.status(handle))

    assert status(TimeoutError(), "a").state is JobState.RUNNING
    assert status(modal.exception.FunctionTimeoutError("t"), "b").failure is FailureKind.TIMEOUT
    assert status(modal.exception.OutputExpiredError(), "c").failure is FailureKind.INFRASTRUCTURE
    assert status(modal.exception.InputCancellation(), "d").state is JobState.CANCELLED
    done = status({"exit_code": 0, "outputs": {"result.pkl": b"r"}, "logs": "hi"}, "e")
    assert done.state is JobState.SUCCEEDED
    assert status(RuntimeError("never asked again"), "e").state is JobState.SUCCEEDED  # terminal status is cached
    handle = JobHandle(job_id="e", provider="modal", provider_job_id="fc-1")
    assert asyncio.run(provider.fetch_outputs(handle, ["result.pkl"])) == {"result.pkl": b"r"}
    assert asyncio.run(provider.logs(handle)) == "hi"
    assert status({"exit_code": 1, "outputs": {}, "logs": ""}, "f").failure is FailureKind.APPLICATION

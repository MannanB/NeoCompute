"""Provider adapters against fake SDK clients.

The fake Hugging Face and Kaggle clients run the real generated bootstrap
script as a local subprocess, so these tests cover everything from the SDK
boundary inward: offers, submission, the bundle, storage, the worker,
results and status mapping. Modal's SDK is patched at the call level.
"""

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

import neocompute as nc
import contract
from neocompute.core.job import FailureKind, JobHandle, JobState
from neocompute.core.resources import GPU, ResourceSpec
from neocompute.core.workload import ImageSpec, python_function_workload
from neocompute.providers import auto_provider_names, get_provider, register_provider
from neocompute.providers import kaggle as kaggle_module
from neocompute.providers._remote import Shipment
from neocompute.providers.huggingface import HuggingFaceProvider
from neocompute.providers.kaggle import KaggleProvider
from neocompute.providers.modal import ModalProvider
from neocompute.runtime import seal
from neocompute.storage import Storage
from neocompute.storage.local import LocalStorage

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
def hf(tmp_path, remote_home):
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
    """Runs each pushed kernel as a local process. ``input`` stands in for /kaggle/input."""

    def __init__(self, workdir):
        self.workdir = Path(workdir)
        self.input = self.workdir / "kaggle-input"
        self.kernels, self.datasets = {}, []
        self.gpu_hours = (30.0, 0.0)  # allowed, used

    def get_config_value(self, name):
        return "tester" if name == "username" else None

    def quota_view(self):
        allowed, used = (timedelta(hours=h) for h in self.gpu_hours)
        gpu = SimpleNamespace(total_time_allowed=allowed, time_used=used)
        return SimpleNamespace(gpu_quota=gpu, quota_refresh_time=datetime(2026, 12, 19))

    def dataset_create_new(self, folder, public=False, quiet=False):
        assert public is False
        meta = json.loads(Path(folder, "dataset-metadata.json").read_text())
        shutil.copytree(folder, self.input / meta["id"])
        self.datasets.append(meta["id"])
        return SimpleNamespace(error=None)

    def dataset_status(self, dataset):
        if dataset not in self.datasets:
            raise RuntimeError("403 Client Error: Forbidden")
        return "ready"

    def kernels_push(self, folder, timeout=None, acc=None, no_run=False):
        meta = json.loads(Path(folder, "kernel-metadata.json").read_text())
        assert all(d in self.datasets for d in meta["dataset_sources"])
        script = Path(folder, meta["code_file"]).read_text()
        log = self.workdir / f"{meta['title']}.log"
        proc = _run_script(script, log)
        self.kernels[meta["id"]] = {"proc": proc, "meta": meta, "source": script, "timeout": timeout, "acc": acc, "log": log, "started": time.time()}
        return SimpleNamespace(error=None, url=f"https://kaggle.example/{meta['id']}")

    def kernels_status(self, ref):
        code = self.kernels[ref]["proc"].poll()
        name = "RUNNING" if code is None else "COMPLETE" if code == 0 else "ERROR"
        return SimpleNamespace(status=SimpleNamespace(name=name), failure_message="" if code in (None, 0) else f"exit {code}")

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
def kaggle(tmp_path, monkeypatch, remote_home):
    api = FakeKaggleApi(tmp_path)
    monkeypatch.setattr(kaggle_module, "render_script", partial(kaggle_module.render_script, input_dir=str(api.input)))

    class FakeKaggle(KaggleProvider):
        name = "kaggle-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return super().from_config({"api": api, **options}, config)

    register_provider("kaggle-fake", FakeKaggle)
    nc.configure(provider="kaggle-fake")
    return api


def test_kaggle_meets_the_contract(kaggle):
    contract.check("kaggle-fake")
    assert len(kaggle.datasets) == 1  # one key, for every kernel


def test_kaggle_end_to_end_cpu(kaggle):
    call = square.spawn(12)
    assert call.get(timeout=120) == 144
    kernel = kaggle.kernels[call.handle.provider_job_id]
    meta = kernel["meta"]
    assert meta["id"] == f"tester/neocompute-{call.job_id}" and meta["title"] == f"neocompute-{call.job_id}"
    assert meta["is_private"] is True and meta["enable_gpu"] is False and kernel["acc"] is None
    assert meta["dataset_sources"] == kaggle.datasets and kernel["timeout"] == "600"
    assert "squaring 12" in call.logs()


def test_kaggle_secrets_are_only_in_the_source_encrypted(kaggle, monkeypatch):
    monkeypatch.setattr(LocalStorage, "remote_secrets", lambda self: {"BUCKET_KEY": "bucket-key-value"})

    @app.function(timeout=600, env={"MODE": "mode-value"})
    def read():
        return [os.environ.get(k) for k in ("BUCKET_KEY", "MODE")]

    call = read.spawn()
    assert call.get(timeout=120) == ["bucket-key-value", "mode-value"]
    source = kaggle.kernels[call.handle.provider_job_id]["source"]
    (key_file,) = kaggle.input.rglob(kaggle_module.KEY_FILE)
    key = json.loads(key_file.read_text())["key"]
    for value in ("bucket-key-value", "mode-value", key):
        assert value not in source and base64.b64encode(value.encode()).decode().rstrip("=") not in source
    assert "bucket-key-value" not in key_file.read_text()


def test_kaggle_makes_a_new_key_when_the_dataset_is_deleted(kaggle):
    assert square.remote(2) == 4
    (old,) = kaggle.datasets
    kaggle.datasets.clear()
    shutil.rmtree(kaggle.input)
    assert square.remote(3) == 9
    assert kaggle.datasets and kaggle.datasets != [old]


def test_kaggle_gpu_hours(kaggle):
    @app.function(gpu=1, timeout=1800)
    def gpu_job():
        return "on gpu"

    call = gpu_job.spawn()
    kernel = kaggle.kernels[call.handle.provider_job_id]
    assert kernel["meta"]["enable_gpu"] is True and kernel["acc"] == "NvidiaTeslaT4"
    assert call.get(timeout=120) == "on gpu"

    kaggle.gpu_hours = (30.0, 29.8)  # 12 minutes left; the job may take 30
    with pytest.raises(nc.NoEligibleOfferError, match="0.2 free GPU hours left this week"):
        gpu_job.spawn()
    kaggle.gpu_hours = (30.0, 30.0)
    get_provider("kaggle-fake")._quota = None  # cached for a minute
    assert "this week's 30 free GPU hours are used up; they reset 2026-12-19" in nc.plan(gpu=1, timeout=600).explain()
    assert square.remote(2) == 4  # CPU jobs don't use them


def test_kaggle_without_a_readable_quota(kaggle):
    kaggle.quota_view = None  # an older SDK
    assert [c.offer.name for c in nc.plan(gpu=1, timeout=600).candidates] == ["NvidiaTeslaT4"]


def test_kaggle_cancel_stops_the_kernel(kaggle):
    @app.function(timeout=600)
    def slow():
        print("started", flush=True)
        time.sleep(300)

    call = slow.spawn()
    proc = kaggle.kernels[call.handle.provider_job_id]["proc"]
    deadline = time.monotonic() + 60
    while "started" not in call.logs():
        assert time.monotonic() < deadline, call.logs()
        time.sleep(0.2)
    call.cancel()
    assert call.status().state is JobState.CANCELLED
    proc.wait(timeout=60)  # it stopped itself: Kaggle's API can't
    asyncio.run(call._provider.cleanup(call.handle))
    assert call.handle.provider_job_id not in kaggle.kernels


def test_kaggle_runs_other_pythons_with_uv(kaggle):
    shipment = Shipment(prefix="jobs/j", url="x", script="", python_version="3.9", requirements=["numpy"], storage_options={})
    source = kaggle_module.render_script(shipment, seal.new_key())
    compile(source, "kernel", "exec")
    assert 'PYTHON, REQUIREMENTS = "3.9"' in source and "numpy" in source


def test_kaggle_options_from_before_the_home_still_load(kaggle):
    nc.configure(providers={"kaggle-fake": {"gpu_hours_per_week": 30, "python_version": "3.12", "max_concurrency": 1}})
    assert get_provider("kaggle-fake").max_concurrency == 1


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


def test_hf_meets_the_contract(hf):
    nc.configure(providers={"hf-fake": {"monthly_credits_usd": 2.0}})
    contract.check("hf-fake")


def test_kaggle_and_colab_are_used_by_default():
    nc.configure(auto_providers=None)
    assert {"kaggle", "colab", "modal", "local"} <= set(auto_provider_names())
    nc.configure(auto_providers=["kaggle", "local"])
    assert auto_provider_names() == ["kaggle", "local"]

"""Google Cloud Batch adapter against a fake API.

The fake runs the real task script (heredoc bootstrap, ``uv`` stand-in) as a
local process, so submission, the bundle, storage, the worker and results
are all exercised. The catalog fake includes decoys (commitments, Spot,
workstation GPUs, other regions) that the price lookup must ignore.
"""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import neocompute as nc
import contract
from neocompute.core.job import FailureKind, JobHandle, JobState
from neocompute.errors import ConfigError
from neocompute.providers import get_provider, register_provider
from neocompute.providers.gcp import MACHINES, GcpProvider, build_batch_job, price_from_catalog, task_script
from neocompute.storage import Storage, open_storage

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake Batch API runs POSIX shell scripts")

app = nc.App("gcp")
REGION = "us-central1"


class Boom(Exception):
    pass


@app.function(timeout=1800)
def square(x):
    print(f"squaring {x}")
    return x * x


@app.function(timeout=1800)
def explode():
    raise Boom("kaboom")


@app.function(timeout=1800, gpu=nc.GPU(type="L4"))
def on_l4():
    return "l4"


def sku(description, price, regions=(REGION,)):
    return {"description": description, "regions": list(regions), "usage_type": "", "unit": "h", "price": price}


CATALOG = [
    sku("E2 Instance Core running in Americas", 0.022),
    sku("E2 Instance Ram running in Americas", 0.003),
    sku("N1 Predefined Instance Core running in Americas", 0.0316),
    sku("N1 Predefined Instance Ram running in Americas", 0.0042),
    sku("Nvidia Tesla T4 GPU running in Americas", 0.35),
    sku("G2 Instance Core running in Americas", 0.0249),
    sku("G2 Instance Ram running in Americas", 0.0029),
    sku("Nvidia L4 GPU running in Americas", 0.56),
    # decoys
    sku("Commitment v1: N1 Cpu in Americas for 1 Year", 0.01),
    sku("Spot Preemptible N1 Predefined Instance Core running in Americas", 0.007),
    sku("Spot Preemptible N1 Predefined Instance Ram running in Americas", 0.0009),
    sku("Nvidia Tesla T4 GPU attached to Spot Preemptible VMs running in Americas", 0.1),
    sku("Nvidia Tesla T4 Virtual Workstation GPU running in Americas", 0.55),
    sku("Nvidia Tesla T4 GPU running in Frankfurt", 0.41, regions=("europe-west3",)),
    sku("N1 Custom Instance Core running in Americas", 0.033),
    sku("Nvidia Tesla A100 80GB GPU running in Americas", 3.9),
    # no A2 vCPU/RAM entries: the A100 price is unknown
]


def t4_price():
    return 0.0316 * 4 + 0.0042 * 15 + 0.35


# Pricing


def test_catalog_prices_are_exact_or_unknown():
    price, used = price_from_catalog(MACHINES["t4"], CATALOG, REGION, spot=False)
    assert price == pytest.approx(t4_price())
    assert "Workstation" not in used and "Spot" not in used
    spot, _ = price_from_catalog(MACHINES["t4"], CATALOG, REGION, spot=True)
    assert spot == pytest.approx(0.007 * 4 + 0.0009 * 15 + 0.1)
    assert price_from_catalog(MACHINES["a100"], CATALOG, REGION, spot=False)[0] is None
    assert price_from_catalog(MACHINES["t4"], CATALOG, "asia-east1", spot=False)[0] is None
    ambiguous = [*CATALOG, sku("Nvidia Tesla T4 GPU (new) running in Americas", 0.2)]
    assert price_from_catalog(MACHINES["t4"], ambiguous, REGION, spot=False)[0] is None


def test_config_validation(tmp_path):
    with pytest.raises(ConfigError, match="credit_as_of"):
        GcpProvider(tmp_path, project="p", credit_usd=300)
    with pytest.raises(ConfigError, match="positive"):
        GcpProvider(tmp_path, project="p", prices={"t4": 0})
    with pytest.raises(ConfigError, match="Unknown gcp machines"):
        GcpProvider(tmp_path, project="p", machines=["tpu"])


def test_batch_job_spec():
    request = {
        "job_name": "nc-job-1",
        "machine": "t4",
        "region": REGION,
        "spot": True,
        "boot_disk_gb": 50,
        "service_account": "runner@p.iam.gserviceaccount.com",
        "timeout": 1800,
        "script": "echo hi",
        "env": {"A": "1"},
    }
    job = build_batch_job(request)
    task = job.task_groups[0].task_spec
    assert task.max_run_duration.total_seconds() == 1800 and task.max_retry_count == 0
    assert task.runnables[0].script.text == "echo hi" and dict(task.environment.variables) == {"A": "1"}
    instance = job.allocation_policy.instances[0]
    assert instance.install_gpu_drivers and instance.policy.machine_type == "n1-standard-4"
    assert instance.policy.accelerators[0].type_ == "nvidia-tesla-t4" and instance.policy.provisioning_model.name == "SPOT"
    assert list(job.allocation_policy.location.allowed_locations) == [f"regions/{REGION}"]
    assert job.allocation_policy.service_account.email == "runner@p.iam.gserviceaccount.com"

    l4 = build_batch_job({**request, "machine": "l4", "spot": False, "service_account": None})
    policy = l4.allocation_policy.instances[0].policy
    assert policy.machine_type == "g2-standard-4" and not policy.accelerators  # GPU is part of the machine type
    assert policy.provisioning_model.name == "STANDARD"
    cpu = build_batch_job({**request, "machine": "cpu"})
    assert not cpu.allocation_policy.instances[0].install_gpu_drivers


def test_task_script_refuses_marker():
    with pytest.raises(ValueError):
        task_script("x\nNEOCOMPUTE_BOOTSTRAP_EOF\n", "3.12")


# A fake Batch API that runs the task script here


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


class FakeGcpApi:
    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.jobs: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.quota = {"NVIDIA_T4_GPUS": 1.0, "NVIDIA_L4_GPUS": 0.0, "NVIDIA_A100_GPUS": 0.0, "GPUS_ALL_REGIONS": 1.0}
        self.catalog_calls = 0
        shims = workdir / "shims"
        shims.mkdir()
        _exe(shims / "python", f'#!/bin/sh\nexec "{sys.executable}" -I "$@"\n')
        self.home = workdir / "home"
        (self.home / ".local" / "bin").mkdir(parents=True)
        _exe(self.home / ".local" / "bin" / "uv", '#!/bin/sh\nwhile [ "$1" != python ]; do shift; done\nshift\nexec python "$@"\n')  # skip `run --no-project --python X [--with R ...] python`
        self.path = f"{shims}{os.pathsep}{os.environ['PATH']}"

    def list_skus(self):
        self.catalog_calls += 1
        return CATALOG

    def gpu_quota(self):
        return dict(self.quota)

    def create_job(self, request):
        assert request["job_name"].startswith("nc-job-") and request["job_name"] == request["job_name"].lower()
        build_batch_job(request)  # the real spec must build
        name = f"projects/p/locations/{REGION}/jobs/{request['job_name']}"
        log = self.workdir / f"{request['job_name']}.log"
        env = {k: v for k, v in os.environ.items() if not k.startswith("NEOCOMPUTE") and k != "PYTHONPATH"}
        if "NEOCOMPUTE_NOTICE_URL" in request["env"]:  # this machine has no metadata server
            env["NEOCOMPUTE_NOTICE_URL"] = (self.workdir / "preempted").as_uri()
        env.update({k: v for k, v in request["env"].items() if k != "NEOCOMPUTE_NOTICE_URL"}, HOME=str(self.home), PATH=self.path)
        with open(log, "wb") as out:
            proc = subprocess.Popen(["sh", "-c", request["script"]], env=env, stdout=out, stderr=subprocess.STDOUT)
        _procs.append(proc)
        self.jobs[name] = {"proc": proc, "log": log, "request": request, "cancelled": False, "codes": []}
        return name

    def get_job(self, name):
        job = self.jobs[name]
        code = job["proc"].poll()
        if job["cancelled"]:
            state = "CANCELLED"
        elif job["codes"]:
            state = "FAILED"
        elif code is None:
            state = "RUNNING"
        else:
            state = "SUCCEEDED" if code == 0 else "FAILED"
        codes = job["codes"] or ([code] if code not in (None, 0) else [])
        return {"state": state, "uid": "uid-" + name[-6:], "exit_codes": codes, "events": [f"Job state is set to {state}"], "run_seconds": 3.0}

    def cancel_job(self, name):
        self.jobs[name]["cancelled"] = True
        self.jobs[name]["proc"].kill()
        self.jobs[name]["proc"].wait()

    def delete_job(self, name):
        self.deleted.append(name)

    def logs(self, uid):
        for name, job in self.jobs.items():
            if name.endswith(uid[4:]):
                return job["log"].read_text()
        return ""


@pytest.fixture
def gcp(tmp_path, remote_home):
    api = FakeGcpApi(tmp_path)
    storage = Storage((tmp_path / "bucket").as_uri(), auto_mkdir=True)

    class FakeGcp(GcpProvider):
        name = "gcp-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "gcp", project="p", storage=storage, api=api, **options)

    register_provider("gcp-fake", FakeGcp)
    return api


def credit(**overrides):
    now = datetime.now(timezone.utc)
    return {
        "credit_usd": 250.0,
        "credit_as_of": (now - timedelta(days=1)).isoformat(),
        "credit_expires": (now + timedelta(days=30)).isoformat(),
        **overrides,
    }


def test_offers_paid_without_credit_and_credits_tier_with_it(gcp):
    gcp.quota["NVIDIA_A100_GPUS"] = 1.0  # quota is fine, but the catalog has no A2 price
    plan = nc.plan(provider="gcp-fake", gpu=1, timeout=1800)
    assert not plan.candidates
    assert f"gcp-fake/t4: costs ${t4_price() * 1.15:.3f}/h (free_only is on)" in plan.explain()
    assert "gcp-fake/a100: cost unknown" in plan.explain()

    nc.configure(providers={"gcp-fake": credit()})
    plan = nc.plan(provider="gcp-fake", gpu=1, timeout=1800)
    assert [c.offer.name for c in plan.candidates] == ["t4"]
    assert plan.candidates[0].quota.name == "gcp_credit"
    assert "gcp-fake/l4: no L4 GPU quota in us-central1" in plan.explain()
    (quota,) = nc.quotas("gcp-fake")
    assert quota.limit == 250 and quota.used == 0 and quota.expires_at is not None
    assert gcp.catalog_calls == 1  # cached on disk for a day
    nc.plan(provider="gcp-fake")
    assert gcp.catalog_calls == 1


def test_credit_must_outlast_the_job(gcp):
    soon = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
    nc.configure(providers={"gcp-fake": credit(credit_expires=soon)})
    plan = nc.plan(provider="gcp-fake", timeout=1800)
    assert not plan.candidates and "before this job's timeout would end" in plan.explain()
    assert nc.plan(provider="gcp-fake", timeout=600).candidates  # ends before expiry

    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    nc.configure(providers={"gcp-fake": credit(credit_expires=past)})
    assert "gcp_credit expired" in nc.plan(provider="gcp-fake").explain()


def test_small_credit_rejects_long_gpu_jobs(gcp):
    nc.configure(providers={"gcp-fake": credit(credit_usd=1.0)})
    plan = nc.plan(provider="gcp-fake", gpu=1, timeout=3 * 3600)
    assert not plan.candidates and "of credit but" in plan.explain()


def test_explicit_prices_replace_the_catalog(gcp):
    nc.configure(providers={"gcp-fake": credit(prices={"cpu": 0.2, "t4": 0.6, "l4": 0.8, "a100": 3.0})})
    plan = nc.plan(provider="gcp-fake", gpu=1)
    assert plan.candidates[0].hourly_cost == pytest.approx(0.6)
    assert gcp.catalog_calls == 0


def test_end_to_end(gcp):
    nc.configure(provider="gcp-fake", providers={"gcp-fake": credit()})
    call = square.spawn(7)
    assert call.get(timeout=120) == 49
    job = gcp.jobs[call.handle.provider_job_id]
    assert job["request"]["machine"] == "cpu" and job["request"]["timeout"] == 1800
    assert "squaring 7" in call.logs()
    with pytest.raises(Boom, match="kaboom"):
        explode.remote()
    (quota,) = nc.quotas("gcp-fake")
    assert 0 < quota.used < 0.01 and quota.reserved == 0  # measured runtime at the CPU price
    asyncio.run(get_provider("gcp-fake").cleanup(call.handle))
    assert gcp.deleted == [call.handle.provider_job_id]


def test_gpu_quota_blocks_offer_with_reason(gcp):
    nc.configure(provider="gcp-fake", providers={"gcp-fake": credit()})
    with pytest.raises(nc.NoEligibleOfferError, match="no L4 GPU quota"):
        on_l4.remote()


def test_status_mapping(gcp):
    nc.configure(providers={"gcp-fake": credit()})
    provider = get_provider("gcp-fake")
    name = f"projects/p/locations/{REGION}/jobs/nc-job-x"
    gcp.jobs[name] = {"proc": subprocess.Popen(["true"]), "log": Path(os.devnull), "cancelled": False, "codes": [50005]}
    _procs.append(gcp.jobs[name]["proc"])
    gcp.jobs[name]["proc"].wait()
    handle = JobHandle(job_id="job-x", provider="gcp-fake", provider_job_id=name, data={"prefix": "jobs/job-x"})
    status = asyncio.run(provider.status(handle))
    assert status.state is JobState.FAILED and status.failure is FailureKind.TIMEOUT
    gcp.jobs[name]["codes"] = [50001]  # Spot VM preempted: may fail over
    assert asyncio.run(provider.status(handle)).failure is FailureKind.INFRASTRUCTURE
    gcp.jobs[name]["cancelled"] = True
    assert asyncio.run(provider.status(handle)).state is JobState.CANCELLED


def test_cancel(gcp):
    nc.configure(provider="gcp-fake", providers={"gcp-fake": credit()})

    @app.function(timeout=1800)
    def slow():
        import time

        time.sleep(60)

    call = slow.spawn()
    call.cancel()
    with pytest.raises(nc.JobCancelledError):
        call.get(timeout=30)


def test_gcs_storage_is_only_for_gcp_jobs(tmp_path):
    storage = open_storage("gs://bucket/prefix")
    assert type(storage).__name__ == "GCSStorage" and storage.remote_accessible
    assert storage.reachable_from("gcp") is None
    assert "needs Google credentials" in storage.reachable_from("modal")
    assert storage.remote_requirements() == ["fsspec", "gcsfs"] and storage.remote_secrets() == {}
    provider = GcpProvider(tmp_path, project="p", storage=Storage("memory://x"))
    provider._storage.remote_accessible = True
    assert provider.storage() is provider._storage
    with pytest.raises(ConfigError, match="needs a home"):
        GcpProvider(tmp_path, project="p").storage()


def test_meets_the_contract(gcp):
    nc.configure(providers={"gcp-fake": credit()})
    contract.check("gcp-fake")


# Spot


def test_spot_offers_have_their_own_price_and_quota(gcp):
    gcp.quota = {"NVIDIA_T4_GPUS": 0.0, "PREEMPTIBLE_NVIDIA_T4_GPUS": 1.0, "GPUS_ALL_REGIONS": 1.0}
    offers = {o.name: o for o in asyncio.run(get_provider("gcp-fake").offers())}
    assert not offers["t4"].available and offers["spot/t4"].available
    assert offers["spot/t4"].spot and offers["spot/t4"].price_per_hour == pytest.approx((0.007 * 4 + 0.0009 * 15 + 0.1) * 1.15, abs=1e-5)
    assert "spot/l4" not in offers and "spot/a100" not in offers  # no exact Spot price: no Spot offer
    gcp.quota = {"NVIDIA_T4_GPUS": 1.0, "GPUS_ALL_REGIONS": 1.0}
    nc.configure(providers={"gcp-fake": {"max_concurrency": 3}})  # a fresh provider, without the cached quota
    assert {o.name: o for o in asyncio.run(get_provider("gcp-fake").offers())}["spot/t4"].available  # standard quota covers Spot


def test_spot_option_says_where_it_moved(tmp_path):
    with pytest.raises(ConfigError, match="spot=True"):
        GcpProvider(tmp_path, project="p", spot=True)


def test_gcp_spot_contract(gcp, tmp_path):
    import contract

    def preempt(handle):
        notice = tmp_path / "preempted"
        notice.write_text("TRUE")
        job = gcp.jobs[handle.provider_job_id]
        assert job["request"]["spot"] and job["request"]["machine"] == "t4"
        assert job["proc"].wait(timeout=60) == 143  # saved and stopped before the VM was
        notice.unlink()
        job["codes"] = [50001]

    nc.configure(free_only=False)
    contract.check_spot("gcp-fake", preempt)

"""RunPod and Vast.ai adapters against fakes.

The fakes start each "container" as a local process running the real
generated command (``python -c <wrapper>``), so the wrapper, bootstrap and
worker all run for real; only the marketplace APIs are stand-ins.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import neocompute as nc
import contract
from neocompute import admin
from neocompute.core.job import FailureKind, JobHandle, JobState
from neocompute.errors import InfrastructureError
from neocompute.providers import get_provider, register_provider
from neocompute.providers._rented import parse_offer_name, render_wrapper
from neocompute.providers.runpod import RunPodError, RunPodProvider
from neocompute.providers.vast import VastError, VastProvider
from neocompute.storage import Storage

app = nc.App("rented")


@app.function(timeout=600, gpu="RTX 4090")
def square(x):
    print(f"squaring {x}")
    return x * x


@app.function(timeout=600, gpu="RTX 4090")
def nap():
    time.sleep(30)


@pytest.fixture
def storage(tmp_path):
    return Storage((tmp_path / "bucket").as_uri(), auto_mkdir=True)


class Containers:
    """Each container is a local process with its own HOME, like a fresh machine."""

    def __init__(self, root: Path):
        self.root = root
        self.procs: dict[str, subprocess.Popen] = {}
        self.deleted: list[str] = []

    def start(self, ident: str, command: list[str], env: dict[str, str]) -> None:
        home = self.root / ident
        home.mkdir(parents=True, exist_ok=True)
        base = {k: v for k, v in os.environ.items() if not k.startswith("NEOCOMPUTE") and k != "PYTHONPATH"}
        argv = [sys.executable if command[0] == "python" else command[0], *command[1:]]
        self.procs[ident] = subprocess.Popen(
            argv, env={**base, "HOME": str(home), "USERPROFILE": str(home), **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def preempt(self, ident: str, notice: bool = True) -> None:
        """Take the machine back: SIGTERM first, or everything on it gone at once."""
        if notice:
            self.procs[ident].terminate()
        else:
            os.killpg(self.procs[ident].pid, signal.SIGKILL)
            self.procs[ident].wait()

    def running(self, ident: str) -> bool | None:
        proc = self.procs.get(ident)
        return None if proc is None else proc.poll() is None

    def delete(self, ident: str) -> None:
        self.deleted.append(ident)
        proc = self.procs.pop(ident, None)
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()

    def close(self) -> None:
        for ident in list(self.procs):
            self.delete(ident)


@pytest.fixture
def containers(tmp_path):
    c = Containers(tmp_path / "machines")
    yield c
    c.close()


# RunPod


CATALOG = {
    ("secure", 1): [
        {"id": "NVIDIA GeForce RTX 4090", "memory": 24, "price": {"secure": 0.69, "community": 0.34}, "maxCount": {"secure": 8, "community": 8},
         "minVcpuCount": 6, "minRam": 41, "secure": True, "community": True, "availability": "HIGH",
         "dataCenters": [{"id": "US-KS-2", "name": "US Kansas 2", "availability": "LOW"}, {"id": "EU-RO-1", "name": "Romania", "availability": "HIGH"}]},
        {"id": "NVIDIA H100 80GB HBM3", "memory": 80, "price": {"secure": 2.69, "community": 1.99}, "maxCount": {"secure": 8, "community": 2},
         "minVcpuCount": 16, "minRam": 125, "secure": True, "community": True, "availability": "NONE"},
        {"id": "NVIDIA A40", "memory": 48, "price": {"secure": 0.40, "community": 0.35}, "maxCount": {"secure": 8, "community": 8},
         "minVcpuCount": 9, "minRam": 50, "secure": True, "community": True, "availability": "HIGH",
         "dataCenters": [{"id": "EU-RO-1", "name": "Romania", "availability": "HIGH"}]},
    ],
    ("community", 1): [
        {"id": "NVIDIA GeForce RTX 4090", "memory": 24, "price": {"secure": 0.69, "community": 0.34}, "maxCount": {"secure": 8, "community": 8},
         "minVcpuCount": 6, "minRam": 41, "secure": True, "community": True, "availability": "LOW"},
    ],
    ("secure", 2): [
        {"id": "NVIDIA GeForce RTX 4090", "memory": 24, "price": {"secure": 0.69, "community": 0.34}, "maxCount": {"secure": 8, "community": 8},
         "minVcpuCount": 6, "minRam": 41, "secure": True, "community": True, "availability": "MEDIUM"},
    ],
}  # fmt: skip


class FakeRunPodApi:
    def __init__(self, containers: Containers):
        self.containers = containers
        self.created: list[dict] = []
        self.polls: dict[str, int] = {}
        self.no_capacity = False
        self.no_spot_prices = False
        self.volumes: list[dict] = []

    def create_volume(self, name, size_gb, data_center):
        volume = {"id": f"vol{len(self.volumes)}", "name": name, "size": size_gb, "dataCenter": data_center}
        self.volumes.append(volume)
        return volume

    def gpus(self, cloud, count):
        return CATALOG.get((cloud, count), [])

    def create_pod(self, body):
        if self.no_capacity:
            raise RunPodError(400, "There are no instances currently available")
        ident = f"pod{len(self.created)}"
        self.created.append(body)
        self.containers.start(ident, body["entrypoint"], {"RUNPOD_POD_ID": ident})
        return {"id": ident, "cost": 0.69, "status": "PROVISIONING"}

    def spot_prices(self, cloud):
        if self.no_spot_prices:
            raise RunPodError(500, "graphql is down")
        return {"NVIDIA GeForce RTX 4090": 0.20} if cloud == "secure" else {"NVIDIA GeForce RTX 4090": 0.10}

    def create_spot_pod(self, spec):
        if self.no_capacity:
            raise RunPodError(400, "There are no instances currently available")
        ident = f"pod{len(self.created)}"
        self.created.append(spec)
        self.containers.start(ident, shlex.split(spec["dockerArgs"]), {"RUNPOD_POD_ID": ident, **{e["key"]: e["value"] for e in spec["env"]}})
        return {"id": ident, "cost": spec["bidPerGpu"] * spec["gpuCount"]}

    def get_pod(self, ident):
        running = self.containers.running(ident)
        if running is None:
            return None
        self.polls[ident] = self.polls.get(ident, 0) + 1
        if self.polls[ident] == 1:
            return {"id": ident, "status": "STARTING"}
        return {"id": ident, "status": "RUNNING" if running else "EXITED"}

    def delete_pod(self, ident):
        self.containers.delete(ident)


@pytest.fixture
def runpod(storage, containers, remote_home):
    api = FakeRunPodApi(containers)

    class FakeRunPod(RunPodProvider):
        name = "runpod-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "runpod", storage=storage, api=api, **options)

    register_provider("runpod-fake", FakeRunPod)
    return api


def test_runpod_offers_show_cloud_and_stock(runpod):
    provider = get_provider("runpod-fake")
    offers = {o.name: o for o in asyncio.run(provider.offers())}
    secure = offers["secure/NVIDIA GeForce RTX 4090"]
    assert secure.available and secure.cloud == "secure" and secure.stock == "high"
    assert secure.price_per_hour == pytest.approx(0.69) and secure.gpu.vram_gb == 24 and secure.cpu == 6 and secure.memory_gb == 41
    pair = offers["secure/NVIDIA GeForce RTX 4090:2"]
    assert pair.price_per_hour == pytest.approx(1.38) and pair.stock == "medium" and pair.gpu.count == 2
    sold_out = offers["secure/NVIDIA H100 80GB HBM3"]
    assert not sold_out.available and "none free" in sold_out.unavailable_reason and sold_out.stock is None
    community = offers["community/NVIDIA GeForce RTX 4090"]
    assert community.price_per_hour == pytest.approx(0.34) and community.stock == "low"
    assert not community.available and "community cloud is off" in community.unavailable_reason

    nc.configure(providers={"runpod-fake": {"clouds": ["secure", "community"]}})
    offers = {o.name: o for o in asyncio.run(get_provider("runpod-fake").offers())}
    assert offers["community/NVIDIA GeForce RTX 4090"].available


def test_runpod_network_volume_pins_pods_to_its_datacenter(runpod, containers):
    nc.configure(provider="runpod-fake", free_only=False, providers={"runpod-fake": {"volume_datacenter": "US-KS-2", "volume_gb": 20, "clouds": ["secure", "community"]}})
    provider = get_provider("runpod-fake")
    offers = {o.name: o for o in asyncio.run(provider.offers())}
    here = offers["secure/NVIDIA GeForce RTX 4090"]
    assert here.available and here.stock == "low"  # US-KS-2's stock, not RunPod-wide
    assert not offers["secure/NVIDIA A40"].available and "US-KS-2" in offers["secure/NVIDIA A40"].unavailable_reason
    assert "Secure Cloud" in offers["community/NVIDIA GeForce RTX 4090"].unavailable_reason

    store = asyncio.run(provider.store())
    assert store.url == "/neocompute-store" and store.local
    assert square.remote(4) == 16
    assert square.remote(5) == 25
    assert runpod.volumes == [{"id": "vol0", "name": "neocompute", "size": 20, "dataCenter": "US-KS-2"}]  # created once
    for body in runpod.created:
        assert body["mounts"] == {"network": [{"volumeId": "vol0", "path": "/neocompute-store"}]}
        assert body["dataCenterIds"] == ["US-KS-2"] and body["cloud"] == "SECURE"


def test_runpod_existing_volume_and_no_volume(runpod):
    from neocompute.errors import ConfigError

    assert asyncio.run(get_provider("runpod-fake").store()) is None  # no volume unless asked for
    with pytest.raises(ConfigError, match="volume_datacenter"):
        RunPodProvider("/tmp/x", volume_id="abc")
    nc.configure(providers={"runpod-fake": {"volume_datacenter": "EU-RO-1", "volume_id": "mine"}})
    provider = get_provider("runpod-fake")
    assert provider.volume() == "mine" and not runpod.volumes


def test_runpod_offers_in_price_comparison(runpod, monkeypatch):
    monkeypatch.setattr("neocompute.admin.prices.available_providers", lambda: ["runpod-fake"])
    result = admin.compare_prices(asyncio.run(admin.offer_catalog()), gpu="RTX 4090", include_unavailable=True)
    rows = {r["offer"]: r for r in result["rows"]}
    assert rows["secure/NVIDIA GeForce RTX 4090"]["cloud"] == "secure" and rows["secure/NVIDIA GeForce RTX 4090"]["stock"] == "high"
    assert rows["community/NVIDIA GeForce RTX 4090"]["available"] is False
    assert "RTX 4090" in {c["family"] for c in result["choices"]}


def test_runpod_end_to_end_deletes_pod(runpod, containers):
    nc.configure(provider="runpod-fake", free_only=False)
    call = square.spawn(7)
    assert call.get(timeout=60) == 49
    body = runpod.created[0]
    assert body["cloud"] == "SECURE" and body["gpu"] == {"id": "NVIDIA GeForce RTX 4090", "count": 1}
    assert body["image"] == f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"
    assert body["entrypoint"][:2] == ["python", "-c"]
    assert containers.deleted == [call.handle.provider_job_id]
    assert "squaring 7" in call.logs()  # kept after the pod is gone
    assert call.handle.data["cloud"] == "secure"


def test_runpod_community_runs_when_enabled(runpod):
    nc.configure(provider="runpod-fake", free_only=False, providers={"runpod-fake": {"clouds": ["secure", "community"]}})
    assert square.remote(3) == 9
    assert runpod.created[0]["cloud"] == "COMMUNITY"  # cheaper, now allowed


def test_runpod_no_capacity_is_infrastructure(runpod):
    runpod.no_capacity = True
    provider = get_provider("runpod-fake")
    offer = next(o for o in asyncio.run(provider.offers()) if o.available)
    with pytest.raises(InfrastructureError, match="could not start"):
        provider.launch(SimpleNamespace(resources=SimpleNamespace(cpu=None, memory_gb=None)), "job-z", offer, "python:3.12-slim", ["python", "-c", "pass"])


def test_runpod_cancel_deletes_pod(runpod, containers):
    nc.configure(provider="runpod-fake", free_only=False)
    call = nap.spawn()
    call.cancel()
    with pytest.raises(nc.JobCancelledError):
        call.get(timeout=30)
    assert call.handle.provider_job_id in containers.deleted


def test_container_that_stops_without_a_result_fails(runpod, storage):
    provider = get_provider("runpod-fake")
    handle = JobHandle(job_id="job-q", provider="runpod-fake", provider_job_id="pod-missing", data={"prefix": "jobs/job-q"})
    provider._write_state("job-q", created_at=time.time(), timeout=60)
    status = asyncio.run(provider.status(handle))
    assert status.state is JobState.FAILED and status.failure is FailureKind.INFRASTRUCTURE
    assert "disappeared" in status.message


# Vast.ai


MACHINES = [
    {"id": 11, "machine_id": 901, "gpu_name": "RTX 4090", "num_gpus": 1, "gpu_ram": 24564, "cpu_cores_effective": 16, "cpu_ram": 64000, "dph_total": 0.30, "min_bid": 0.10, "datacenter": False},
    {"id": 12, "machine_id": 902, "gpu_name": "RTX 4090", "num_gpus": 1, "gpu_ram": 24564, "cpu_cores_effective": 8, "cpu_ram": 32000, "dph_total": 0.45, "min_bid": 0.20, "datacenter": True},
    {"id": 13, "machine_id": 903, "gpu_name": "RTX 4090", "num_gpus": 1, "gpu_ram": 24564, "cpu_cores_effective": 12, "cpu_ram": 48000, "dph_total": 0.52, "min_bid": 0.18, "datacenter": True},
    {"id": 14, "machine_id": 903, "gpu_name": "A100 SXM4", "num_gpus": 2, "gpu_ram": 81920, "cpu_cores_effective": 32, "cpu_ram": 256000, "dph_total": 2.10, "datacenter": True},
]  # fmt: skip


class FakeVastApi:
    def __init__(self, containers: Containers):
        self.containers = containers
        self.queries: list[dict] = []
        self.created: list[tuple[int, dict]] = []
        self.taken: set[int] = set()
        self.polls: dict[str, int] = {}
        self.disks: list[dict] = []

    def search_volumes(self, query):
        machine = query["machine_id"]["eq"]
        return [{"id": 7000 + machine, "machine_id": machine, "disk_space": 500}]

    def volumes(self):
        return [dict(v) for v in self.disks]

    def search(self, query):
        self.queries.append(query)

        def fits(machine):
            for field, rule in query.items():
                if not isinstance(rule, dict) or field not in machine:
                    continue
                value = machine[field]
                if "eq" in rule and value != rule["eq"]:
                    return False
                if "in" in rule and value not in rule["in"]:
                    return False
                if "gte" in rule and value < rule["gte"]:
                    return False
            return True

        return [dict(m) for m in MACHINES if fits(m)]

    def create_instance(self, ask_id, body):
        if ask_id in self.taken:
            raise VastError(404, "error 404/3603: no_such_ask Instance type by id %d is not available." % ask_id)
        ident = 500 + len(self.created)
        self.created.append((ask_id, body))
        info = body.get("volume_info")
        if info and info["create_new"]:
            machine = next(m for m in MACHINES if m["id"] == ask_id)["machine_id"]
            assert info["volume_id"] == 7000 + machine  # space sold on the same machine
            self.disks.append({"id": 300 + len(self.disks), "machine_id": machine, "disk_space": info["size"]})
        self.containers.start(str(ident), body["args"], {"CONTAINER_ID": str(ident)})
        return ident

    def instance(self, ident):
        running = self.containers.running(ident)
        if running is None:
            return None
        self.polls[ident] = self.polls.get(ident, 0) + 1
        if self.polls[ident] == 1:
            return {"id": int(ident), "actual_status": "loading", "status_msg": "pulling image"}
        return {"id": int(ident), "actual_status": "running" if running else "exited"}

    def destroy_instance(self, ident):
        self.containers.delete(ident)


@pytest.fixture
def vast(storage, containers, remote_home):
    api = FakeVastApi(containers)

    class FakeVast(VastProvider):
        name = "vast-fake"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "vast", storage=storage, api=api, **options)

    register_provider("vast-fake", FakeVast)
    return api


def test_vast_groups_machines_by_cloud_with_stock(vast):
    offers = {o.name: o for o in asyncio.run(get_provider("vast-fake").offers())}
    secure = offers["secure/RTX 4090"]
    assert secure.cloud == "secure" and secure.stock == "low" and secure.available
    assert secure.price_per_hour == pytest.approx(0.45) and secure.cpu == 8 and secure.memory_gb == pytest.approx(31.2)
    community = offers["community/RTX 4090"]
    assert community.price_per_hour == pytest.approx(0.30) and not community.available
    assert offers["secure/A100 SXM4:2"].gpu.count == 2 and offers["secure/A100 SXM4:2"].gpu.vram_gb == 80
    query = vast.queries[0]
    assert query["rentable"] == {"eq": True} and query["verified"] == {"eq": True} and query["reliability"] == {"gte": 0.95}


def test_vast_end_to_end_skips_a_taken_machine(vast, containers):
    vast.taken.add(12)  # rented by someone else between the search and the rent
    nc.configure(provider="vast-fake", free_only=False)
    call = square.spawn(5)
    assert call.get(timeout=60) == 25
    ask, body = vast.created[0]
    assert ask == 13  # the next secure machine, never the community one
    assert body["runtype"] == "args" and body["args"][:2] == ["python", "-c"] and body["cancel_unavail"] is True
    assert containers.deleted == [call.handle.provider_job_id]
    assert "squaring 5" in call.logs()


def test_vast_volume_is_made_on_the_first_machine_and_pins_later_jobs(vast):
    nc.configure(provider="vast-fake", free_only=False, providers={"vast-fake": {"volume_gb": 50}})
    provider = get_provider("vast-fake")
    assert asyncio.run(provider.store()) is None  # made by the first job
    assert square.remote(2) == 4
    ask, body = vast.created[0]
    assert ask == 12 and body["volume_info"] == {"create_new": True, "volume_id": 7902, "size": 50, "mount_path": "/neocompute-store"}
    assert provider.volume() == {"id": 300, "machine_id": 902}
    assert asyncio.run(provider.store()).url == "/neocompute-store"

    provider._offers = None
    offers = asyncio.run(provider.offers())
    assert {o.name for o in offers} == {"secure/RTX 4090", "spot/secure/RTX 4090"} and offers[0].price_per_hour == pytest.approx(0.45)  # only machine 902
    assert square.remote(3) == 9
    ask, body = vast.created[1]
    assert ask == 12 and body["volume_info"] == {"create_new": False, "volume_id": 300, "mount_path": "/neocompute-store"}

    vast.taken.add(12)  # the volume's machine is rented out: no other machine will do
    offer = next(o for o in offers if o.name == "secure/RTX 4090")
    workload = SimpleNamespace(resources=SimpleNamespace(cpu=None, memory_gb=None, gpu=None))
    with pytest.raises(InfrastructureError, match="could be rented"):
        provider.launch(workload, "job-v", offer, "python:3.12-slim", ["python", "-c", "pass"])


def test_vast_existing_volume(vast):
    from neocompute.errors import ConfigError

    vast.disks.append({"id": 42, "machine_id": 903, "disk_space": 100})
    nc.configure(providers={"vast-fake": {"volume_id": 42}})
    provider = get_provider("vast-fake")
    assert provider.volume() == {"id": 42, "machine_id": 903}
    assert {o.name for o in asyncio.run(provider.offers())} == {"secure/RTX 4090", "secure/A100 SXM4:2", "spot/secure/RTX 4090"}  # machine 903's
    nc.configure(providers={"vast-fake": {"volume_id": 99}})
    with pytest.raises(ConfigError, match="not found"):
        get_provider("vast-fake").volume()


def test_vast_community_and_nothing_left(vast):
    nc.configure(provider="vast-fake", free_only=False, providers={"vast-fake": {"clouds": ["secure", "community"]}})
    assert square.remote(2) == 4
    assert vast.created[0][0] == 11  # the cheaper community machine

    vast.taken.update({11, 12, 13})
    provider = get_provider("vast-fake")
    offer = next(o for o in asyncio.run(provider.offers()) if o.name == "secure/RTX 4090")
    workload = SimpleNamespace(resources=SimpleNamespace(cpu=None, memory_gb=None, gpu=None))
    with pytest.raises(InfrastructureError, match="could be rented"):
        provider.launch(workload, "job-n", offer, "python:3.12-slim", ["python", "-c", "pass"])


# The wrapper itself


def _run_wrapper(tmp_path, storage, script, timeout=60):
    wrapper = render_wrapper(
        script=script, env={"GREETING": "hello"}, job_url=storage.url_for("jobs/w"), storage_options=storage.remote_options(), timeout=timeout
    )
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    subprocess.run([sys.executable, "-c", wrapper], env=env, timeout=120, check=True, capture_output=True)
    return home


def test_wrapper_reports_exit_code_and_log(tmp_path, storage):
    script = "import os, sys; print('says', os.environ['GREETING']); sys.exit(7)"
    _run_wrapper(tmp_path, storage, script)
    assert asyncio.run(storage.get("jobs/w/exit_code")) == b"7"
    assert b"says hello" in asyncio.run(storage.get("jobs/w/job.log"))


def test_wrapper_enforces_timeout(tmp_path, storage):
    started = time.monotonic()
    _run_wrapper(tmp_path, storage, "import time; print('working', flush=True); time.sleep(60)", timeout=2)
    assert time.monotonic() - started < 40
    assert asyncio.run(storage.get("jobs/w/exit_code")) == b"124"
    assert b"working" in asyncio.run(storage.get("jobs/w/job.log"))


def test_wrapper_never_runs_a_job_twice(tmp_path, storage):
    script = "print('ran once')"
    _run_wrapper(tmp_path, storage, script)
    asyncio.run(storage.put("jobs/w/exit_code", b"stale"))
    _run_wrapper(tmp_path, storage, script)  # the container restarted
    assert asyncio.run(storage.get("jobs/w/exit_code")) == b"stale"


def test_offer_names_round_trip():
    assert parse_offer_name("secure/NVIDIA GeForce RTX 4090") == ("secure", "NVIDIA GeForce RTX 4090", 1)
    assert parse_offer_name("community/A100 SXM4:2") == ("community", "A100 SXM4", 2)


def test_wrapper_payload(storage):
    wrapper = render_wrapper(script="pass", env={"TOKEN": "s3cret"}, job_url="file:///x", storage_options={}, timeout=5)
    payload = json.loads(base64.b64decode(wrapper.split('b64decode("')[1].split('")')[0]))
    assert payload["env"] == {"TOKEN": "s3cret"} and payload["destroy"] is None


def test_prices_need_no_home_but_jobs_do(containers, tmp_path):
    api = FakeRunPodApi(containers)

    class Homeless(RunPodProvider):
        name = "runpod-homeless"

        @classmethod
        def availability(cls, options):
            return None

        @classmethod
        def from_config(cls, options, config):
            return cls(config.state_dir / "runpod", storage=None, api=api, **options)

    register_provider("runpod-homeless", Homeless)
    provider = get_provider("runpod-homeless")
    assert any(o.available for o in asyncio.run(provider.offers()))  # prices and stock without a home
    nc.configure(provider="runpod-homeless", free_only=False)
    with pytest.raises(nc.NoEligibleOfferError, match="needs a home"):
        square.remote(1)
    assert not api.created


def test_runpod_meets_the_contract(runpod):
    nc.configure(free_only=False)
    contract.check("runpod-fake")


def test_vast_meets_the_contract(vast):
    nc.configure(free_only=False)
    contract.check("vast-fake")


# Spot


posix = pytest.mark.skipif(os.name == "nt", reason="Windows processes cannot be asked to stop")


def test_runpod_spot_offers_and_pod(runpod):
    offers = {o.name: o for o in asyncio.run(get_provider("runpod-fake").offers())}
    spot = offers["spot/secure/NVIDIA GeForce RTX 4090"]
    assert spot.spot and spot.available and spot.base_name == "secure/NVIDIA GeForce RTX 4090"
    assert spot.price_per_hour == pytest.approx(0.23, abs=1e-3)  # 0.20 x spot_bid 1.15
    assert offers["spot/secure/NVIDIA GeForce RTX 4090:2"].price_per_hour == pytest.approx(0.46, abs=1e-3)
    assert "spot/secure/NVIDIA A40" not in offers  # no bid price
    assert not offers["spot/community/NVIDIA GeForce RTX 4090"].available  # community is off, spot or not

    nc.configure(provider="runpod-fake", free_only=False, spot=True)
    call = square.spawn(6)
    assert call.get(timeout=60) == 36
    pod = runpod.created[0]
    assert pod["bidPerGpu"] == pytest.approx(0.23, abs=1e-3) and pod["cloudType"] == "SECURE" and pod["gpuTypeId"] == "NVIDIA GeForce RTX 4090"
    assert call.handle.data["spot"] and "squaring 6" in call.logs()


def test_runpod_without_spot_prices_still_has_on_demand(runpod):
    runpod.no_spot_prices = True
    offers = asyncio.run(get_provider("runpod-fake").offers())
    assert offers and not any(o.spot for o in offers)


def test_vast_spot_bids_on_the_cheapest_machine(vast):
    offers = {o.name: o for o in asyncio.run(get_provider("vast-fake").offers())}
    assert offers["spot/secure/RTX 4090"].price_per_hour == pytest.approx(0.207, abs=1e-3)  # machine 13: lowest bid, not lowest price
    assert "spot/secure/A100 SXM4:2" not in offers  # no min_bid
    nc.configure(provider="vast-fake", free_only=False, spot=True)
    assert square.remote(5) == 25
    ask, body = vast.created[0]
    assert ask == 13 and body["price"] == pytest.approx(0.207, abs=1e-3)
    assert {q["type"] for q in vast.queries} == {"bid", "on-demand"}


def test_on_demand_never_sends_a_bid(vast):
    nc.configure(provider="vast-fake", free_only=False)
    assert square.remote(5) == 25
    assert "price" not in vast.created[0][1]


def test_spot_prices_compare_with_on_demand(runpod, monkeypatch):
    monkeypatch.setattr("neocompute.admin.prices.available_providers", lambda: ["runpod-fake"])
    result = admin.compare_prices(asyncio.run(admin.offer_catalog()), gpu="RTX 4090")
    rows = {r["offer"]: r for r in result["rows"]}
    assert rows["spot/secure/NVIDIA GeForce RTX 4090"]["spot_saves"] == pytest.approx(1 - 0.23 / 0.69, abs=1e-2)
    assert rows["secure/NVIDIA GeForce RTX 4090"]["spot_saves"] is None
    choice = next(c for c in result["choices"] if c["family"] == "RTX 4090")
    assert choice["min_per_gpu_hour"] == pytest.approx(0.69) and choice["min_spot_per_gpu_hour"] == pytest.approx(0.23, abs=1e-3)


@posix
def test_runpod_spot_contract(runpod, containers):
    nc.configure(free_only=False)
    contract.check_spot("runpod-fake", lambda handle: containers.preempt(handle.provider_job_id))


@posix
def test_vast_spot_contract(vast, containers):
    nc.configure(free_only=False)
    contract.check_spot("vast-fake", lambda handle: containers.preempt(handle.provider_job_id))


@posix
def test_spot_container_gone_without_notice_is_preempted_and_deleted(vast, containers):
    nc.configure(provider="vast-fake", free_only=False, max_preemptions=0)

    @app.function(timeout=600, gpu="RTX 4090", spot="only")
    def long_nap():
        time.sleep(60)

    call = long_nap.spawn()
    while call.status().state is not JobState.RUNNING:
        time.sleep(0.1)
    containers.preempt(call.handle.provider_job_id, notice=False)
    with pytest.raises(nc.PreemptedError, match="lost its spot machine"):
        call.get(timeout=30)
    assert containers.deleted == [call.handle.provider_job_id]  # or Vast.ai would resume it later


def test_spot_bid_must_be_a_winning_one(tmp_path):
    from neocompute.errors import ConfigError

    with pytest.raises(ConfigError, match="spot_bid"):
        VastProvider(tmp_path, spot_bid=0.9)


def test_runpod_graphql_requests(monkeypatch):
    from neocompute.providers.runpod import GRAPHQL_URL, RunPodApi

    sent = []

    def send(method, url, body=None):
        sent.append((method, url, body))
        if "SpotPrices" in body["query"]:
            return {"data": {"gpuTypes": [{"id": "A", "lowestPrice": {"minimumBidPrice": 0.2}}, {"id": "B", "lowestPrice": None}]}}
        return {"data": {"podRentInterruptable": {"id": "p1", "costPerHr": 0.23}}} if body["variables"]["input"]["name"] == "ok" else {"errors": [{"message": "outbid"}]}

    api = RunPodApi("key")
    monkeypatch.setattr(api, "_send", send)
    assert api.spot_prices("secure") == {"A": 0.2}
    assert sent[0][:2] == ("POST", GRAPHQL_URL) and sent[0][2]["variables"] == {"input": {"gpuCount": 1, "secureCloud": True}}
    assert api.create_spot_pod({"name": "ok"}) == {"id": "p1", "cost": 0.23}
    with pytest.raises(RunPodError, match="outbid"):
        api.create_spot_pod({"name": "no"})

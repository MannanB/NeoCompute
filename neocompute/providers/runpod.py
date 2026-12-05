"""RunPod provider: one pod per job, on RunPod's secure or community cloud.

RunPod rents GPU pods by the hour from two pools: **Secure Cloud** (RunPod's
own datacenter hardware) and **Community Cloud** (machines run by individual
hosts, cheaper). Its GPU catalog (``GET /v2/catalog/gpus``) gives, for each
cloud and GPU count, the price and how much is free right now (``HIGH``,
``MEDIUM``, ``LOW`` or ``NONE``). Offers are read from it every time the
scheduler plans (cached for 30 seconds), so a GPU that has sold out shows as
unavailable with the reason, and the scheduler moves on.

How a job runs, and why community offers are off by default, is in
``neocompute.providers._rented``. Every offer is paid, so ``free_only``
rejects this provider; set ``free_only=False`` to use it. Job files travel
through ``Config.storage``, which must be reachable from the internet.

**Network volume.** Set ``volume_datacenter`` (e.g. ``"US-KS-2"``) and
neocompute creates a network volume there named ``neocompute``
(``volume_gb``, 50 GB by default, billed by RunPod per GB-month while it
exists), or set ``volume_id`` too to use one you have. It is mounted at
``/neocompute-store`` in every pod and becomes this provider's own store:
source volumes (datasets, models) are built once and kept there, and
writable volumes and checkpoints live there when there is no home. A network
volume lives in one datacenter and works only in Secure Cloud, so with one
set, every pod runs in that datacenter, stock is read for that datacenter
only, and community offers are unavailable.

Options: ``api_key`` (default ``RUNPOD_API_KEY`` or ``ncpt login runpod``),
``clouds`` (["secure"]; add "community" to allow community pods),
``gpu_counts`` ([1, 2, 4, 8]), ``gpus`` (GPU type ids to offer; default
all), ``image`` ("python:{python}-slim"), ``disk_gb`` (40),
``max_concurrency`` (2), ``volume_datacenter`` (none), ``volume_id`` (none:
create one), ``volume_gb`` (50).
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from neocompute._http import ssl_context
from neocompute.core.resources import ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers._rented import CLOUDS, STORE_PATH, RentedGpuProvider, offer_name, parse_offer_name
from neocompute.providers.base import ProviderStore

BASE_URL = "https://api.runpod.io/v2"
_STOCK = {"HIGH": "high", "MEDIUM": "medium", "LOW": "low"}
_PHASES = {
    "PROVISIONING": "starting",
    "STARTING": "starting",
    "RUNNING": "running",
    "EXITED": "ended",
    "ERROR": "ended",
    "TERMINATED": "gone",
}


def _api_key(options: dict[str, Any] | None = None) -> str | None:
    from neocompute.credentials import stored_credentials

    return (options or {}).get("api_key") or os.environ.get("RUNPOD_API_KEY") or stored_credentials("runpod").get("api_key")


class RunPodError(InfrastructureError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"RunPod API: HTTP {status} {detail}")
        self.status = status
        self.detail = detail


class RunPodApi:
    """The few REST v2 endpoints this adapter needs (standard library HTTP)."""

    def __init__(self, api_key: str, base_url: str = BASE_URL) -> None:
        self.api_key = api_key
        self.base_url = base_url

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None, query: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30, context=ssl_context()) as response:
                text = response.read().decode()
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")
            try:
                problem = json.loads(raw)
                detail = problem.get("detail") or problem.get("title") or raw
            except ValueError:
                detail = raw
            raise RunPodError(exc.code, str(detail)[:300]) from exc
        except urllib.error.URLError as exc:
            raise InfrastructureError(f"RunPod API unreachable: {exc.reason}") from exc
        return json.loads(text) if text else None

    def gpus(self, cloud: str, count: int) -> list[dict[str, Any]]:
        """GPU types with price and availability for ``count`` GPUs in ``cloud`` (``secure`` or ``community``)."""
        query = {"include": "AVAILABILITY", "product": "POD", "cloud": cloud.upper(), "count": count}
        return (self._request("GET", "/catalog/gpus", query=query) or {}).get("gpus", [])

    def create_volume(self, name: str, size_gb: int, data_center: str) -> dict[str, Any]:
        return self._request("POST", "/network-volumes", {"name": name, "size": int(size_gb), "dataCenter": data_center})

    def create_pod(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/pods", body)

    def get_pod(self, pod_id: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/pods/{urllib.parse.quote(pod_id)}")
        except RunPodError as exc:
            if exc.status == 404:
                return None
            raise

    def delete_pod(self, pod_id: str) -> None:
        try:
            self._request("DELETE", f"/pods/{urllib.parse.quote(pod_id)}")
        except RunPodError as exc:
            if exc.status != 404:
                raise


class RunPodProvider(RentedGpuProvider):
    name = "runpod"
    label = "RunPod"
    destroy_hook = {"url": f"{BASE_URL}/pods/{{id}}", "id_env": "RUNPOD_POD_ID", "key_env": "RUNPOD_API_KEY"}

    def __init__(
        self,
        root: Any,
        *,
        api_key: str | None = None,
        gpus: list[str] | None = None,
        volume_datacenter: str | None = None,
        volume_id: str | None = None,
        volume_gb: int = 50,
        api: Any = None,
        **options: Any,
    ) -> None:
        super().__init__(root, **options)
        if volume_id and not volume_datacenter:
            raise ConfigError("RunPod's volume_id needs volume_datacenter too: the datacenter the volume is in")
        if int(volume_gb) < 10:
            raise ConfigError("RunPod network volumes are at least 10 GB")
        self.api_key = api_key
        self.gpus = set(gpus) if gpus else None
        self.volume_datacenter = volume_datacenter
        self.volume_id = volume_id
        self.volume_gb = int(volume_gb)
        self._volume_lock = threading.Lock()
        self._api = api

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if options.get("api") is None and not _api_key(options):
            return "no credentials (run `ncpt login runpod` or set RUNPOD_API_KEY)"
        return None

    @property
    def api(self) -> Any:
        if self._api is None:
            key = _api_key({"api_key": self.api_key})
            if not key:
                raise ConfigError("No RunPod API key")
            self._api = RunPodApi(key)
        return self._api

    # Network volume

    def volume(self) -> str | None:
        """The network volume's id, creating it on first use; ``None`` without ``volume_datacenter``."""
        if not self.volume_datacenter:
            return None
        if self.volume_id:
            return self.volume_id
        with self._volume_lock:
            path = self.root / "volume.json"
            saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if saved.get("datacenter") == self.volume_datacenter and saved.get("id"):
                return str(saved["id"])
            created = self.api.create_volume("neocompute", self.volume_gb, self.volume_datacenter)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"id": created["id"], "datacenter": self.volume_datacenter}), encoding="utf-8")
            return str(created["id"])

    async def store(self) -> ProviderStore | None:
        """The network volume, mounted in every pod; reachable only from jobs."""
        if not self.volume_datacenter:
            return None
        await asyncio.to_thread(self.volume)
        return ProviderStore(url=STORE_PATH, local=True)

    async def market(self) -> list[ComputeOffer]:
        combos = [(cloud, count) for cloud in CLOUDS for count in self.gpu_counts]
        listings = await asyncio.gather(*(asyncio.to_thread(self.api.gpus, cloud, count) for cloud, count in combos))
        offers: list[ComputeOffer] = []
        for (cloud, count), gpus in zip(combos, listings):
            for gpu in gpus:
                ident = str(gpu.get("id") or "")
                if not ident or (self.gpus and ident not in self.gpus) or gpu.get(cloud) is False:
                    continue
                if (gpu.get("maxCount") or {}).get(cloud, count) < count:
                    continue
                per_gpu = (gpu.get("price") or {}).get(cloud)
                if not per_gpu:
                    continue
                dc = self.volume_datacenter
                if dc:  # pods run where the network volume is
                    here = next((d for d in gpu.get("dataCenters") or [] if d.get("id") == dc), {})
                    stock = _STOCK.get(str(here.get("availability") or "").upper())
                    blocked = (
                        "your network volume needs Secure Cloud" if cloud != "secure"
                        else self.cloud_blocked(cloud) or (None if stock else f"none free in {dc}, where your network volume is")
                    )
                else:
                    stock = _STOCK.get(str(gpu.get("availability") or "").upper())
                    blocked = self.cloud_blocked(cloud) or (None if stock else f"none free in RunPod's {cloud} cloud right now")
                offers.append(
                    ComputeOffer(
                        provider=self.name,
                        name=offer_name(cloud, ident, count),
                        gpu=GPUOffer(type=ident, count=count, vram_gb=gpu.get("memory")),
                        # the catalog's figures are for the whole pod at this GPU count
                        cpu=float(gpu["minVcpuCount"]) if gpu.get("minVcpuCount") else None,
                        memory_gb=float(gpu["minRam"]) if gpu.get("minRam") else None,
                        price_per_hour=float(per_gpu) * count,
                        available=blocked is None,
                        unavailable_reason=blocked,
                        cloud=cloud,
                        stock=stock,
                    )
                )
        return offers

    def launch(self, workload: Workload, job_id: str, offer: ComputeOffer, image: str, command: list[str]) -> tuple[str, float | None]:
        cloud, gpu, count = parse_offer_name(offer.name)
        body: dict[str, Any] = {
            "name": f"neocompute-{job_id}",
            "image": image,
            "gpu": {"id": gpu, "count": count},
            "cloud": cloud.upper(),
            "disk": self.disk_gb,
            "entrypoint": command,
        }
        volume = self.volume()
        if volume:
            body["mounts"] = {"network": [{"volumeId": volume, "path": STORE_PATH}]}
            body["dataCenterIds"] = [self.volume_datacenter]
        spec = workload.resources
        if spec.cpu:
            body["gpu"]["minVcpuCountPerGpu"] = max(1, -(-int(spec.cpu) // count))
        if spec.memory_gb:
            body["gpu"]["minRamPerGpu"] = max(1, -(-int(spec.memory_gb) // count))
        try:
            pod = self.api.create_pod(body)
        except RunPodError as exc:
            if exc.status in (400, 409):
                raise InfrastructureError(f"RunPod could not start {gpu} x{count} in its {cloud} cloud: {exc.detail}", job_id=job_id) from exc
            raise
        return str(pod["id"]), pod.get("cost")

    def container(self, ident: str) -> tuple[str, str | None]:
        pod = self.api.get_pod(ident)
        if pod is None:
            return "gone", None
        status = str(pod.get("status") or "").upper()
        return _PHASES.get(status, "starting"), status.lower() or None

    def destroy(self, ident: str) -> None:
        self.api.delete_pod(ident)

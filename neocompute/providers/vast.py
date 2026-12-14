"""Vast.ai provider: one instance per job, rented from Vast.ai's GPU market.

Vast.ai is a marketplace: every offer is one machine a host has listed, and
it is rentable until someone takes it. Its **Secure Cloud** offers come from
certified datacenters (Tier 2/3 or ISO 27001); the rest are **community**
machines run by individual hosts (only verified hosts are used).

Offers are read from the market search every time the scheduler plans
(cached for 30 seconds), grouped by cloud, GPU model and GPU count: the
price is the cheapest machine's, the specs are that machine's, and
``stock`` says how many machines offer it (``high`` 10 or more, ``medium``
3 or more, ``low`` fewer). At submit the market is searched again for
machines that fit the job, cheapest first; if one is taken before it can be
rented, the next is tried.

How a job runs, and why community offers are off by default, is in
``neocompute.providers._rented``. Every offer is paid, so ``free_only``
rejects this provider; set ``free_only=False`` to use it. Job files travel
through your home, which must be reachable from the internet.

**Spot.** Every machine can also be rented *interruptible*: you bid per hour,
and the instance is stopped, without notice, when someone bids more or rents
the machine on demand. Spot offers are priced at what neocompute bids (and
you pay): ``spot_bid`` (1.15) times the machine's ``min_bid``.

**Volume.** Vast.ai volumes are local: a volume lives on one machine and
can only be mounted by instances on that machine. Set ``volume_gb`` and the
first job creates one on the machine it rents (billed by that host per
GB-month while it exists), or set ``volume_id`` to use one you have. From
then on it is mounted at ``/neocompute-store`` in every instance and becomes
this provider's own store (source volumes are built once and kept there),
and **every job
runs on that machine**: offers are that machine's, and when it is rented out
or offline there are none. Delete the volume in the Vast.ai console (and
``<state_dir>/vast/volume.json``) to go back to the whole market.

Options: ``api_key`` (default ``VAST_API_KEY``, the ``vastai`` CLI's key
file, or ``ncpt login vast``), ``clouds`` (["secure"]; add "community"),
``gpu_counts`` ([1, 2, 4, 8]), ``min_reliability`` (0.95),
``image`` ("python:{python}-slim"), ``disk_gb`` (40), ``spot_bid`` (1.15),
``max_concurrency`` (2), ``volume_gb`` (none: no volume), ``volume_id`` (none).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from neocompute._http import ssl_context
from neocompute.core.resources import SPOT_PREFIX, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers._rented import STORE_PATH, RentedGpuProvider, bid, offer_name, parse_offer_name, stock_level
from neocompute.providers.base import ProviderStore

log = logging.getLogger("neocompute.vast")

BASE_URL = "https://console.vast.ai/api/v0"
_ENDED = {"exited", "offline", "unknown", "stopped"}


def key_file() -> Path:
    """Where the ``vastai`` CLI keeps its API key."""
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "vastai" / "vast_api_key"


def _api_key(options: dict[str, Any] | None = None) -> str | None:
    key = (options or {}).get("api_key") or os.environ.get("VAST_API_KEY")
    if key:
        return key
    for path in (key_file(), Path.home() / ".vast_api_key"):
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
    return None


class VastError(InfrastructureError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"Vast.ai API: HTTP {status} {detail}")
        self.status = status
        self.detail = detail


class VastApi:
    """The few endpoints this adapter needs (standard library HTTP)."""

    def __init__(self, api_key: str, base_url: str = BASE_URL) -> None:
        self.api_key = api_key
        self.base_url = base_url

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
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
                detail = problem.get("msg") or problem.get("error") or problem.get("detail") or raw
            except ValueError:
                detail = raw
            raise VastError(exc.code, str(detail)[:300]) from exc
        except urllib.error.URLError as exc:
            raise InfrastructureError(f"Vast.ai API unreachable: {exc.reason}") from exc
        return json.loads(text) if text else None

    def search(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        offers = (self._request("POST", "/bundles/", query) or {}).get("offers", [])
        return [offers] if isinstance(offers, dict) else list(offers)

    def create_instance(self, ask_id: int, body: dict[str, Any]) -> int:
        result = self._request("PUT", f"/asks/{int(ask_id)}/", body) or {}
        if not result.get("success", True) or "new_contract" not in result:
            raise VastError(200, str(result.get("msg") or result.get("error") or result))
        return int(result["new_contract"])

    def search_volumes(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        """Volume offers: space hosts sell on their machines."""
        offers = (self._request("POST", "/volumes/search", query) or {}).get("offers", [])
        return [offers] if isinstance(offers, dict) else list(offers)

    def volumes(self) -> list[dict[str, Any]]:
        return list((self._request("GET", "/volumes") or {}).get("volumes", []))

    def instance(self, ident: str) -> dict[str, Any] | None:
        try:
            result = self._request("GET", f"/instances/{urllib.parse.quote(ident)}/") or {}
        except VastError as exc:
            if exc.status == 404:
                return None
            raise
        found = result.get("instances")
        return found if isinstance(found, dict) and found else None

    def destroy_instance(self, ident: str) -> None:
        try:
            self._request("DELETE", f"/instances/{urllib.parse.quote(ident)}/")
        except VastError as exc:
            if exc.status != 404:
                raise


class VastProvider(RentedGpuProvider):
    name = "vast"
    label = "Vast.ai"
    destroy_hook = {"url": f"{BASE_URL}/instances/{{id}}/", "id_env": "CONTAINER_ID", "key_env": "CONTAINER_API_KEY"}

    def __init__(
        self,
        root: Any,
        *,
        api_key: str | None = None,
        min_reliability: float = 0.95,
        volume_gb: int | None = None,
        volume_id: int | None = None,
        api: Any = None,
        **options: Any,
    ) -> None:
        super().__init__(root, **options)
        self.api_key = api_key
        self.min_reliability = float(min_reliability)
        self.volume_gb = int(volume_gb) if volume_gb else None
        self.volume_id = int(volume_id) if volume_id else None
        self._volume_lock = threading.Lock()
        self._api = api

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if options.get("api") is None and not _api_key(options):
            return "no credentials (run `ncpt login vast` or set VAST_API_KEY)"
        return None

    @property
    def api(self) -> Any:
        if self._api is None:
            key = _api_key({"api_key": self.api_key})
            if not key:
                raise ConfigError("No Vast.ai API key")
            self._api = VastApi(key)
        return self._api

    # Volume

    def _volume_file(self) -> Any:
        return self.root / "volume.json"

    def volume(self) -> dict[str, Any] | None:
        """``{"id", "machine_id"}`` of the volume jobs use, once there is one."""
        if not (self.volume_gb or self.volume_id):
            return None
        with self._volume_lock:
            path = self._volume_file()
            saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
            if saved and (not self.volume_id or saved.get("id") == self.volume_id):
                return saved
            if not self.volume_id:
                return None  # the next job creates it
            found = next((v for v in self.api.volumes() if int(v.get("id", -1)) == self.volume_id), None)
            if found is None:
                raise ConfigError(f"Vast.ai volume {self.volume_id} not found (`vastai show volumes` lists yours)")
            return self._save_volume(found)

    def _save_volume(self, volume: dict[str, Any]) -> dict[str, Any]:
        record = {"id": int(volume["id"]), "machine_id": int(volume["machine_id"])}
        path = self._volume_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
        return record

    async def store(self) -> ProviderStore | None:
        """The volume, mounted in every instance on its machine; reachable only from jobs."""
        return ProviderStore(url=STORE_PATH, local=True) if await asyncio.to_thread(self.volume) else None

    def _volume_for(self, machine: dict[str, Any], volume: dict[str, Any] | None) -> dict[str, Any] | None:
        """``volume_info`` for renting ``machine``: the existing volume, a new one, or none."""
        if volume:
            return {"create_new": False, "volume_id": volume["id"], "mount_path": STORE_PATH}
        if not self.volume_gb:
            return None
        space = self.api.search_volumes({"machine_id": {"eq": machine.get("machine_id")}, "disk_space": {"gte": self.volume_gb}, "limit": 5})
        if not space:
            log.info("No volume space for sale on Vast.ai machine %s; renting it without a volume", machine.get("machine_id"))
            return None
        return {"create_new": True, "volume_id": space[0]["id"], "size": self.volume_gb, "mount_path": STORE_PATH}

    def _record_new_volume(self, machine_id: Any, known: set[int]) -> None:
        for found in self.api.volumes():
            if found.get("machine_id") == machine_id and int(found.get("id", -1)) not in known:
                self._save_volume(found)
                return
        log.warning("Created a Vast.ai volume on machine %s but could not find it in your volumes", machine_id)

    def _price(self, machine: dict[str, Any], spot: bool) -> float | None:
        """USD per hour for the whole machine: its price, or what to bid for it."""
        value = machine.get("min_bid" if spot else "dph_total")
        if value is None or (spot and not float(value)):
            return None
        return bid(float(value), self.spot_bid) if spot else float(value)

    def _query(self, *, secure: bool, spot: bool = False, **filters: Any) -> dict[str, Any]:
        query: dict[str, Any] = {
            "rentable": {"eq": True},
            "rented": {"eq": False},
            "verified": {"eq": True},
            "external": {"eq": False},
            "reliability": {"gte": self.min_reliability},
            "num_gpus": {"in": list(self.gpu_counts)},
            "disk_space": {"gte": self.disk_gb},
            "type": "bid" if spot else "on-demand",
            "order": [["min_bid" if spot else "dph_total", "asc"]],
            "limit": 1000,
            **filters,
        }
        if secure:
            query["datacenter"] = {"eq": True}
        return query

    def _pin(self) -> dict[str, Any]:
        """Search filters that keep jobs on the volume's machine, once there is a volume."""
        volume = self.volume()
        return {"machine_id": {"eq": volume["machine_id"]}} if volume else {}

    async def market(self) -> list[ComputeOffer]:
        pin = await asyncio.to_thread(self._pin)
        on_demand, spot = await asyncio.gather(self._market(pin, spot=False), self._market(pin, spot=True))
        return [*on_demand, *spot]

    async def _market(self, pin: dict[str, Any], *, spot: bool) -> list[ComputeOffer]:
        secure, everything = await asyncio.gather(
            asyncio.to_thread(self.api.search, self._query(secure=True, spot=spot, **pin)),
            asyncio.to_thread(self.api.search, self._query(secure=False, spot=spot, **pin)),
        )
        secure_ids = {m.get("id") for m in secure}
        groups: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
        for machine in [*secure, *(m for m in everything if m.get("id") not in secure_ids)]:
            if not machine.get("gpu_name") or not machine.get("num_gpus") or self._price(machine, spot) is None:
                continue
            cloud = "secure" if machine.get("id") in secure_ids else "community"
            groups.setdefault((cloud, str(machine["gpu_name"]), int(machine["num_gpus"])), []).append(machine)
        offers: list[ComputeOffer] = []
        for (cloud, gpu, count), machines in sorted(groups.items()):
            cheapest = min(machines, key=lambda m: self._price(m, spot) or 0)
            blocked = self.cloud_blocked(cloud)
            offers.append(
                ComputeOffer(
                    provider=self.name,
                    name=(SPOT_PREFIX if spot else "") + offer_name(cloud, gpu, count),
                    gpu=GPUOffer(type=gpu, count=count, vram_gb=_gb(cheapest.get("gpu_ram"))),
                    cpu=float(cheapest["cpu_cores_effective"]) if cheapest.get("cpu_cores_effective") else None,
                    memory_gb=_gb(cheapest.get("cpu_ram")),
                    price_per_hour=self._price(cheapest, spot),
                    spot=spot,
                    available=blocked is None,
                    unavailable_reason=blocked,
                    cloud=cloud,
                    stock=stock_level(len(machines)),
                )
            )
        return offers

    def launch(self, workload: Workload, job_id: str, offer: ComputeOffer, image: str, command: list[str]) -> tuple[str, float | None]:
        cloud, gpu, count = parse_offer_name(offer.base_name)
        spec = workload.resources
        volume = self.volume()
        filters: dict[str, Any] = {"gpu_name": {"eq": gpu}, "num_gpus": {"eq": count}, "limit": 10, **self._pin()}
        if spec.cpu:
            filters["cpu_cores_effective"] = {"gte": spec.cpu}
        if spec.memory_gb:
            filters["cpu_ram"] = {"gte": spec.memory_gb * 1024}
        if spec.gpu and spec.gpu.min_vram:
            filters["gpu_ram"] = {"gte": spec.gpu.min_vram * 1024}
        machines = self.api.search(self._query(secure=cloud == "secure", spot=offer.spot, **filters))
        if cloud == "community":  # the search returns secure machines too: rent the cheaper community ones
            secure_ids = {m.get("id") for m in self.api.search(self._query(secure=True, spot=offer.spot, **filters))}
            machines = [m for m in machines if m.get("id") not in secure_ids]
        body = {
            "image": image,
            "disk": self.disk_gb,
            "runtype": "args",
            "args": command,
            "label": f"neocompute-{job_id}",
            "cancel_unavail": True,
        }
        problems: list[str] = []
        for machine in sorted(machines, key=lambda m: self._price(m, offer.spot) or math.inf):
            price = self._price(machine, offer.spot)
            if offer.spot and price is None:
                continue
            volume_info = self._volume_for(machine, volume)
            known = {int(v.get("id", -1)) for v in self.api.volumes()} if volume_info and volume_info["create_new"] else set()
            try:
                ident = self.api.create_instance(machine["id"], {
                    **body,
                    **({"price": price} if offer.spot else {}),  # a bid makes it interruptible
                    **({"volume_info": volume_info} if volume_info else {}),
                })
            except VastError as exc:
                if exc.status in (404, 410) or "no_such_ask" in exc.detail or "not available" in exc.detail:
                    problems.append(exc.detail)
                    continue  # rented by someone else since the search
                raise
            if volume_info and volume_info["create_new"]:
                with self._volume_lock:
                    self._record_new_volume(machine.get("machine_id"), known)
            return str(ident), price
        why = f" (last: {problems[-1]})" if problems else ""
        if volume and not machines:
            why = f": your volume is on machine {volume['machine_id']}, which has none free right now"
        raise InfrastructureError(f"No {gpu} x{count} machine in Vast.ai's {cloud} cloud could be rented{' on spot' if offer.spot else ''}{why}", job_id=job_id)

    def container(self, ident: str) -> tuple[str, str | None]:
        instance = self.api.instance(ident)
        if instance is None:
            return "gone", None
        status = str(instance.get("actual_status") or "").lower()
        detail = instance.get("status_msg") or status or None
        if status == "running":
            return "running", None
        if status in _ENDED:
            return "ended", detail
        return "starting", detail

    def destroy(self, ident: str) -> None:
        self.api.destroy_instance(ident)


def _gb(megabytes: Any) -> float | None:
    """Vast.ai reports memory in MB."""
    return round(float(megabytes) / 1024, 1) if megabytes else None

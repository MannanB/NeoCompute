"""Lightning AI provider: Lightning Jobs through ``lightning_sdk``.

A job runs a Docker image (``python:<version>``) with a command on a chosen
machine (``Machine.T4``, ``Machine.L4``, ``Machine.CPU`` and so on). Prices
come from the teamspace's machine list (``Teamspace.list_machines``, the
``cost`` field, taken as USD per hour). Lightning gives new accounts free
monthly credits, but the SDK does not report the balance of a personal
teamspace, so set ``monthly_credits_usd`` to your plan's allowance:
neocompute then tracks spending locally against it. With the default of 0
every offer is paid and ``free_only`` rejects it.

A job's files travel through your home, which must be reachable
from the internet (``s3://...`` or ``hf://buckets/...``). The job runs the
bootstrap script, which installs requirements, fetches the job bundle,
runs the worker and uploads ``result.pkl``.

Limits:

* Lightning has no per-job secrets: storage credentials are passed as job
  environment variables, which members of your teamspace can see.
* Job status has no exit code; a hard time limit comes from wrapping the
  command in ``timeout``, and a timeout is recognised by the run time.
* Lightning retries interrupted machines itself only if asked; neocompute
  sets one attempt and does its own failover.

Options: ``teamspace`` (``owner/name``; default: your default teamspace),
``monthly_credits_usd`` (0), ``max_concurrency`` (4), ``machines``
(machine names to offer; default a CPU and the single-GPU machines).

Interruptible machines are the spot offers (``spot/T4``). Lightning documents
no notice before it takes one back.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import SPOT_PREFIX, Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError
from neocompute.providers._remote import HomeProvider, Shipment
from neocompute.storage import Storage

if TYPE_CHECKING:
    from neocompute.config import Config

QUOTA_NAME = "lightning_credits"
_PRICE_TTL = 3600.0

# Machine name -> (GPU type, count, VRAM per GPU in GB, vCPUs, memory in GB). The SDK reports only the
# accelerator count, so CPU and memory are approximate lower bounds; check them before relying on them.
# Prices are never taken from here.
MACHINES: dict[str, tuple[str | None, int, float | None, float, float]] = {
    "CPU": (None, 0, None, 4, 16),
    "T4": ("T4", 1, 16, 4, 16),
    "L4": ("L4", 1, 24, 4, 16),
    "L40S": ("L40S", 1, 48, 8, 32),
    "A100": ("A100", 1, 80, 12, 85),
    "H100": ("H100", 1, 80, 26, 200),
}
DEFAULT_MACHINES = ("CPU", "T4", "L4", "L40S", "A100", "H100")


def _credentials_present() -> bool:
    from neocompute.credentials import load_lightning_key

    load_lightning_key()  # a key saved by `ncpt login lightning`
    if any(os.environ.get(k) for k in ("LIGHTNING_API_KEY", "LIGHTNING_AUTH_TOKEN", "LIGHTNING_AUTH_TOKEN_FILE")):
        return True
    path = os.environ.get("LIGHTNING_CREDENTIAL_PATH", str(Path.home() / ".lightning" / "credentials.json"))
    return Path(path).exists()


class LightningProvider(HomeProvider):
    name = "lightning"
    label = "Lightning"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        teamspace: str | None = None,
        monthly_credits_usd: float = 0.0,
        max_concurrency: int = 4,
        machines: tuple[str, ...] | list[str] = DEFAULT_MACHINES,
        interruptible: bool | None = None,
        storage: Storage | None = None,
        sdk: Any = None,
    ) -> None:
        unknown = [m for m in machines if m not in MACHINES]
        if unknown:
            raise ConfigError(f"Unknown Lightning machines {unknown}; known: {', '.join(MACHINES)}")
        if interruptible is not None:
            raise ConfigError(
                "lightning: the interruptible option moved: use @app.function(spot=True) or \"only\", "
                "or spot = true at the top level of the config for every function"
            )
        super().__init__(root, storage, max_concurrency)
        self.teamspace = teamspace
        self.monthly_credits_usd = monthly_credits_usd
        self.machines = tuple(machines)
        self._sdk = sdk
        self._prices: tuple[float, dict[tuple[str, bool], float]] | None = None

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> LightningProvider:
        from neocompute.credentials import load_lightning_key

        load_lightning_key()
        return super().from_config(options, config)  # type: ignore[return-value]

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if importlib.util.find_spec("lightning_sdk") is None:
            return "not installed (pip install 'neocompute[lightning]')"
        if not _credentials_present():
            return "no credentials (run `ncpt login lightning`, `lightning login` or set LIGHTNING_API_KEY)"
        return None

    @property
    def sdk(self) -> Any:
        if self._sdk is None:
            import lightning_sdk

            self._sdk = lightning_sdk
        return self._sdk

    # Discovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=True,
            spot=True,
            max_concurrency=self.max_concurrency,
            notes=("Secrets are passed as job environment variables, visible to your teamspace.",),
        )

    def _teamspace(self) -> Any:
        return self.sdk.Teamspace(name=self.teamspace) if self.teamspace else self.sdk.Teamspace()

    async def _machine_prices(self) -> dict[tuple[str, bool], float]:
        """(machine, spot) -> USD per hour."""
        if self._prices is None or time.monotonic() - self._prices[0] > _PRICE_TTL:

            def _list() -> dict[tuple[str, bool], float]:
                prices: dict[tuple[str, bool], float] = {}
                for machine in self._teamspace().list_machines():
                    for spot, cost in ((False, machine.cost), (True, machine.interruptible_cost)):
                        for key in (machine.name, machine.slug, machine.family, machine.instance_type):
                            if key and cost is not None:
                                prices.setdefault((str(key).upper(), spot), float(cost))
                return prices

            self._prices = (time.monotonic(), await asyncio.to_thread(_list))
        return self._prices[1]

    def _slug(self, name: str) -> str:
        return str(getattr(self.sdk.Machine, name).slug)

    async def offers(self) -> list[ComputeOffer]:
        prices = await self._machine_prices()
        offers = []
        for name, spot in [(m, spot) for m in self.machines for spot in (False, True)]:
            gpu_type, count, vram, cpu, memory = MACHINES[name]
            price = prices.get((self._slug(name).upper(), spot), prices.get((name, spot)))
            if spot and not price:
                continue
            offers.append(
                ComputeOffer(
                    provider=self.name,
                    name=(SPOT_PREFIX if spot else "") + name,
                    gpu=GPUOffer(type=gpu_type, count=count, vram_gb=vram) if gpu_type else None,
                    cpu=cpu,
                    memory_gb=memory,
                    spot=spot,
                    price_per_hour=price,  # None (unknown) if this teamspace does not list it
                    quota=QUOTA_NAME if self.monthly_credits_usd > 0 else None,
                )
            )
        return offers

    def quota_policies(self) -> list[QuotaPolicy]:
        if self.monthly_credits_usd <= 0:
            return []
        return [QuotaPolicy(name=QUOTA_NAME, limit=self.monthly_credits_usd, period="monthly")]

    # Job lifecycle

    def start(self, workload: Workload, job_id: str, offer: ComputeOffer, shipment: Shipment) -> tuple[str, dict[str, Any]]:
        name = f"neocompute-{job_id}"
        job = self.sdk.Job.run(
            name=name,
            machine=getattr(self.sdk.Machine, offer.base_name),
            command=f"timeout --signal=TERM --kill-after=30 {workload.resources.timeout} python -c {shlex.quote(shipment.script)}",
            image=f"python:{shipment.python_version}",
            teamspace=self.teamspace,
            env=shipment.all_env,
            interruptible=offer.spot,
            max_run_attempts=1,
            tags=["neocompute"],
        )
        return str(getattr(job, "id", None) or name), {"name": name, "teamspace": self.teamspace}

    def _job(self, handle: JobHandle) -> Any:
        return self.sdk.Job(handle.data["name"], teamspace=handle.data.get("teamspace"))

    async def status(self, handle: JobHandle) -> JobStatus:
        def _read() -> tuple[str, float | None, str]:
            job = self._job(handle)
            state = str(getattr(job.status, "value", job.status))
            started: datetime | None = job.started_at
            stopped: datetime | None = job.stopped_at
            runtime = (stopped - started).total_seconds() if started and stopped else None
            return state, runtime, str(getattr(job, "stop_reason", None) or "")

        state, runtime, reason = await asyncio.to_thread(_read)
        timeout = handle.data.get("timeout")
        timed_out = runtime is not None and timeout is not None and runtime >= timeout - 5
        common = {"message": f"Lightning status {state}", "runtime_seconds": runtime}
        if state in ("NotCreated", "Pending"):
            return JobStatus(state=JobState.PENDING, **common)
        if state in ("Running", "Stopping"):
            return JobStatus(state=JobState.RUNNING, **common)
        if state == "Completed":
            return JobStatus(state=JobState.SUCCEEDED, exit_code=0, **common)
        if state == "Stopped" and self._cancelled(handle):
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, **common)
        if timed_out:
            return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, **common)
        if handle.data.get("spot") and (state == "Stopped" or "EVICTED" in reason.upper()):
            return JobStatus(state=JobState.FAILED, failure=FailureKind.PREEMPTED, **common)
        # Failed, or Stopped by someone else.
        return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, **common)

    async def logs(self, handle: JobHandle) -> str:
        return await asyncio.to_thread(lambda: str(self._job(handle).logs))

    def stop(self, handle: JobHandle) -> None:
        self._job(handle).stop()

    def release(self, handle: JobHandle) -> None:
        self._job(handle).delete()

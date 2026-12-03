"""Lightning AI provider: Lightning Jobs through ``lightning_sdk``.

A job runs a Docker image (``python:<version>``) with a command on a chosen
machine (``Machine.T4``, ``Machine.L4``, ``Machine.CPU`` and so on). Prices
come from the teamspace's machine list (``Teamspace.list_machines``, the
``cost`` field, taken as USD per hour). Lightning gives new accounts free
monthly credits, but the SDK does not report the balance of a personal
teamspace, so set ``monthly_credits_usd`` to your plan's allowance:
neocompute then tracks spending locally against it. With the default of 0
every offer is paid and ``free_only`` rejects it.

A job's files travel through ``Config.storage``, which must be reachable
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
(machine names to offer; default a CPU and the single-GPU machines),
``interruptible`` (False).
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

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers.base import Provider
from neocompute.runtime import bootstrap
from neocompute.storage import ArtifactStore, Storage, open_storage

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


class LightningProvider(Provider):
    name = "lightning"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        teamspace: str | None = None,
        monthly_credits_usd: float = 0.0,
        max_concurrency: int = 4,
        machines: tuple[str, ...] | list[str] = DEFAULT_MACHINES,
        interruptible: bool = False,
        storage: Storage | None = None,
        sdk: Any = None,
    ) -> None:
        unknown = [m for m in machines if m not in MACHINES]
        if unknown:
            raise ConfigError(f"Unknown Lightning machines {unknown}; known: {', '.join(MACHINES)}")
        self.root = Path(root).expanduser().absolute()
        self.teamspace = teamspace
        self.monthly_credits_usd = monthly_credits_usd
        self.max_concurrency = max_concurrency
        self.machines = tuple(machines)
        self.interruptible = interruptible
        self._storage = storage
        self._sdk = sdk
        self._prices: tuple[float, dict[str, float | None]] | None = None

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> LightningProvider:
        from neocompute.credentials import load_lightning_key

        load_lightning_key()
        root = options.pop("root", config.state_dir / "lightning")
        storage = open_storage(config.storage, **config.storage_options) if config.storage else None
        return cls(root, storage=storage, **options)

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

    def storage(self) -> Storage:
        if self._storage is None or not self._storage.remote_accessible:
            raise ConfigError(
                "The lightning provider moves job files through storage: set Config.storage to an "
                "s3:// or hf://buckets/... URL"
            )
        return self._storage

    # Discovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=True,
            custom_images=True,
            code_mounts=True,
            volumes=True,
            secrets=True,
            cancellation=True,
            logs=True,
            quota_discovery=False,
            max_timeout=None,
            max_concurrency=self.max_concurrency,
            notes=("Secrets are passed as job environment variables, visible to your teamspace.",),
        )

    def _teamspace(self) -> Any:
        return self.sdk.Teamspace(name=self.teamspace) if self.teamspace else self.sdk.Teamspace()

    async def _machine_prices(self) -> dict[str, float | None]:
        if self._prices is None or time.monotonic() - self._prices[0] > _PRICE_TTL:

            def _list() -> dict[str, float | None]:
                prices: dict[str, float | None] = {}
                for machine in self._teamspace().list_machines():
                    cost = machine.interruptible_cost if self.interruptible else machine.cost
                    for key in (machine.name, machine.slug, machine.family, machine.instance_type):
                        if key and cost is not None:
                            prices.setdefault(str(key).upper(), float(cost))
                return prices

            self._prices = (time.monotonic(), await asyncio.to_thread(_list))
        return self._prices[1]

    def _slug(self, name: str) -> str:
        return str(getattr(self.sdk.Machine, name).slug)

    async def offers(self) -> list[ComputeOffer]:
        self.storage()  # fail early, with the reason, if jobs could not run
        prices = await self._machine_prices()
        offers = []
        for name in self.machines:
            gpu_type, count, vram, cpu, memory = MACHINES[name]
            price = prices.get(self._slug(name).upper(), prices.get(name))
            offers.append(
                ComputeOffer(
                    provider=self.name,
                    name=name,
                    gpu=GPUOffer(type=gpu_type, count=count, vram_gb=vram) if gpu_type else None,
                    cpu=cpu,
                    memory_gb=memory,
                    price_per_hour=price,  # None (unknown) if this teamspace does not list it
                    quota=QUOTA_NAME if self.monthly_credits_usd > 0 else None,
                )
            )
        return offers

    def quota_policies(self) -> list[QuotaPolicy]:
        if self.monthly_credits_usd <= 0:
            return []
        return [QuotaPolicy(name=QUOTA_NAME, unit="usd", limit=self.monthly_credits_usd, period="monthly")]

    # Job lifecycle

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        storage = self.storage()
        prefix = f"jobs/{job_id}"
        files = await asyncio.to_thread(bundle.job_files, workload)
        await asyncio.gather(*(storage.put(f"{prefix}/{name}", data) for name, data in files.items()))
        runtime = await ArtifactStore(storage).put(bundle.runtime_archive(), suffix=".zip")
        script = bootstrap.render(
            python_version=workload.image.python_version,
            requirements=bundle.requirements(workload, storage.remote_requirements()),
            runtime_url=runtime.url,
            runtime_sha256=runtime.sha256,
            job_url=storage.url_for(prefix),
            storage_options=storage.remote_options(),
        )
        timeout = workload.resources.timeout
        command = f"timeout --signal=TERM --kill-after=30 {int(timeout)} python -c {shlex.quote(script)}"
        name = f"neocompute-{job_id}"
        env = {"PYTHONUNBUFFERED": "1", **workload.env, **storage.remote_secrets(), **workload.secrets}
        try:
            job = await asyncio.to_thread(
                self.sdk.Job.run,
                name=name,
                machine=getattr(self.sdk.Machine, offer.name),
                command=command,
                image=f"python:{workload.image.python_version}",
                teamspace=self.teamspace,
                env=env,
                interruptible=self.interruptible,
                max_run_attempts=1,
                tags=["neocompute"],
            )
        except Exception as exc:
            await storage.delete_prefix(prefix)
            raise InfrastructureError(f"Lightning rejected the job: {exc}", job_id=job_id) from exc
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=str(getattr(job, "id", None) or name),
            function=workload.name,
            data={"name": name, "teamspace": self.teamspace, "prefix": prefix, "timeout": timeout},
        )

    def _job(self, handle: JobHandle) -> Any:
        return self.sdk.Job(handle.data["name"], teamspace=handle.data.get("teamspace"))

    def _cancel_marker(self, job_id: str) -> Path:
        return self.root / "cancelled" / job_id

    async def status(self, handle: JobHandle) -> JobStatus:
        def _read() -> tuple[str, float | None]:
            job = self._job(handle)
            state = str(getattr(job.status, "value", job.status))
            started: datetime | None = job.started_at
            stopped: datetime | None = job.stopped_at
            runtime = (stopped - started).total_seconds() if started and stopped else None
            return state, runtime

        state, runtime = await asyncio.to_thread(_read)
        timeout = handle.data.get("timeout")
        timed_out = runtime is not None and timeout is not None and runtime >= timeout - 5
        common = {"message": f"Lightning status {state}", "runtime_seconds": runtime}
        if state in ("NotCreated", "Pending"):
            return JobStatus(state=JobState.PENDING, **common)
        if state in ("Running", "Stopping"):
            return JobStatus(state=JobState.RUNNING, **common)
        if state == "Completed":
            return JobStatus(state=JobState.SUCCEEDED, exit_code=0, **common)
        if state == "Stopped" and self._cancel_marker(handle.job_id).exists():
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, **common)
        if timed_out:
            return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, **common)
        # Failed, or Stopped by someone else (for example an interruptible machine was reclaimed).
        return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, **common)

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        storage = self.storage()
        found: dict[str, bytes] = {}
        for name in names:
            try:
                found[name] = await storage.get(f"{handle.data['prefix']}/{name}")
            except FileNotFoundError:
                pass
        return found

    async def logs(self, handle: JobHandle) -> str:
        return await asyncio.to_thread(lambda: str(self._job(handle).logs))

    async def cancel(self, handle: JobHandle) -> None:
        if (await self.status(handle)).state.is_terminal:
            return
        marker = self._cancel_marker(handle.job_id)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        await asyncio.to_thread(lambda: self._job(handle).stop())

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        await asyncio.to_thread(lambda: self._job(handle).delete())
        await self.storage().delete_prefix(handle.data["prefix"])
        self._cancel_marker(handle.job_id).unlink(missing_ok=True)

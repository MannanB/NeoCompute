"""Hugging Face Jobs provider.

Jobs run any Docker image with a command, billed per minute on the chosen
hardware flavor. There is no free tier: the Hub requires a positive credit
balance, and the monthly compute credits of PRO, Team and Enterprise plans
count toward it (https://huggingface.co/docs/hub/jobs-pricing). Offers are
therefore paid, and ``free_only`` rejects them, unless you set
``monthly_credits_usd`` to your plan's included credit. That allowance is
tracked locally, because the Hub does not report the balance.

A job's files travel through storage. If ``Config.storage`` is
remote-reachable it is used; otherwise a private bucket
``<namespace>/neocompute`` holds them. The job runs a bootstrap script in
``python:<version>`` that installs the requirements, fetches the runtime and
job bundle, runs the worker and uploads ``result.pkl``. The storage
credential (your HF token) reaches the job as an encrypted job secret.

Options: ``namespace``, ``image``, ``monthly_credits_usd`` (0), ``max_concurrency`` (8), ``token``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import InfrastructureError
from neocompute.providers.base import Provider, ProviderStore
from neocompute.runtime import bootstrap
from neocompute.storage import ArtifactStore, Storage, open_storage

if TYPE_CHECKING:
    from neocompute.config import Config

QUOTA_NAME = "hf_credits"
_UNIT_HOURS = {"second": 3600.0, "minute": 60.0, "hour": 1.0}
_HARDWARE_TTL = 3600.0


def _number(text: str | None) -> float | None:
    match = re.search(r"[\d.]+", text or "")
    return float(match.group()) if match else None


class HuggingFaceProvider(Provider):
    name = "huggingface"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        namespace: str | None = None,
        image: str | None = None,
        monthly_credits_usd: float = 0.0,
        max_concurrency: int = 8,
        token: str | None = None,
        storage: Storage | None = None,
        store_storage: Storage | None = None,
        api: Any = None,
    ) -> None:
        self.root = Path(root).expanduser().absolute()
        self._store_storage = store_storage
        self.namespace = namespace
        self.image = image
        self.monthly_credits_usd = monthly_credits_usd
        self.max_concurrency = max_concurrency
        self.token = token
        self._storage = storage
        self._api = api
        self._hardware: tuple[float, list[ComputeOffer]] | None = None

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> HuggingFaceProvider:
        root = options.pop("root", config.state_dir / "huggingface")
        storage = None
        if config.storage:
            candidate = open_storage(config.storage, **config.storage_options)
            if candidate.remote_accessible:
                storage = candidate
        return cls(root, storage=storage, **options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if importlib.util.find_spec("huggingface_hub") is None:
            return "not installed (pip install 'neocompute[huggingface]')"
        from huggingface_hub import get_token

        if not (options.get("token") or get_token()):
            return "no credentials (run `ncpt login huggingface`)"
        return None

    @property
    def api(self) -> Any:
        if self._api is None:
            from huggingface_hub import HfApi

            self._api = HfApi(token=self.token)
        return self._api

    def _namespace(self) -> str:
        if self.namespace is None:
            self.namespace = self.api.whoami()["name"]
        return self.namespace

    def storage(self) -> Storage:
        if self._storage is None:
            from neocompute.storage.huggingface import HuggingFaceStorage

            self._storage = HuggingFaceStorage.for_bucket(f"{self._namespace()}/neocompute", token=self.token)
        return self._storage

    async def store(self) -> ProviderStore:
        """The private bucket ``<namespace>/neocompute``, under ``store/``."""
        if self._store_storage is None:
            from neocompute.storage.huggingface import HuggingFaceStorage

            namespace = await asyncio.to_thread(self._namespace)
            self._store_storage = HuggingFaceStorage.for_bucket(f"{namespace}/neocompute", token=self.token)
        storage = self._store_storage
        await asyncio.to_thread(storage._prepare)
        return ProviderStore(
            url=storage.url_for("store"),
            options=storage.remote_options(),
            secrets=storage.remote_secrets(),
            requirements=tuple(storage.remote_requirements()),
            client_url=storage.url_for("store"),
            client_options=dict(storage.options),
        )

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
        )

    async def offers(self) -> list[ComputeOffer]:
        if self._hardware is None or time.monotonic() - self._hardware[0] > _HARDWARE_TTL:
            hardware = await asyncio.to_thread(self.api.list_jobs_hardware)
            self._hardware = (time.monotonic(), [self._offer(hw) for hw in hardware])
        return self._hardware[1]

    def _offer(self, hw: Any) -> ComputeOffer:
        per_hour = _UNIT_HOURS.get(str(hw.unit_label).lower())
        gpu = None
        if hw.accelerator is not None:
            count = int(_number(hw.accelerator.quantity) or 1)
            total = _number(hw.accelerator.vram)
            gpu = GPUOffer(type=hw.accelerator.model, count=count, vram_gb=total / count if total else None)
        return ComputeOffer(
            provider=self.name,
            name=hw.name,
            gpu=gpu,
            cpu=_number(hw.cpu),
            memory_gb=_number(hw.ram),
            price_per_hour=float(hw.unit_cost_usd) * per_hour if per_hour else None,
            quota=QUOTA_NAME if self.monthly_credits_usd > 0 else None,
        )

    def quota_policies(self) -> list[QuotaPolicy]:
        if self.monthly_credits_usd <= 0:
            return []
        return [QuotaPolicy(name=QUOTA_NAME, unit="usd", limit=self.monthly_credits_usd, period="monthly")]

    # Job lifecycle

    def _job_prefix(self, job_id: str) -> str:
        return f"jobs/{job_id}"

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        storage = await asyncio.to_thread(self.storage)
        prefix = self._job_prefix(job_id)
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
        try:
            info = await asyncio.to_thread(
                self.api.run_job,
                image=self.image or f"python:{workload.image.python_version}",
                command=["python", "-c", script],
                env={"PYTHONUNBUFFERED": "1"},
                secrets={**storage.remote_secrets(), **workload.secrets},
                flavor=offer.name,
                timeout=workload.resources.timeout,
                labels={"neocompute-job": job_id},
                namespace=self.namespace,
            )
        except Exception as exc:
            await storage.delete_prefix(prefix)
            raise InfrastructureError(f"Hugging Face rejected the job: {exc}", job_id=job_id) from exc
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=info.id,
            function=workload.name,
            data={
                "namespace": self.namespace,
                "flavor": offer.name,
                "timeout": workload.resources.timeout,
                "prefix": prefix,
                "url": getattr(info, "url", None),
            },
        )

    def _cancel_marker(self, job_id: str) -> Path:
        return self.root / "cancelled" / job_id

    async def status(self, handle: JobHandle) -> JobStatus:
        info = await asyncio.to_thread(self.api.inspect_job, job_id=handle.provider_job_id, namespace=handle.data.get("namespace"))
        stage = str(getattr(info.status.stage, "value", info.status.stage)).upper()
        message = info.status.message
        runtime = info.durations.running_secs if info.durations else None
        timeout = handle.data.get("timeout")
        timed_out = bool(message and re.search(r"time(d)?[ -]?out", message, re.I)) or (
            runtime is not None and timeout is not None and runtime >= timeout - 5
        )
        common = {"message": message, "runtime_seconds": runtime}
        if stage == "SCHEDULING":
            return JobStatus(state=JobState.PENDING, **common)
        if stage == "RUNNING":
            return JobStatus(state=JobState.RUNNING, **common)
        if stage == "COMPLETED":
            return JobStatus(state=JobState.SUCCEEDED, exit_code=0, **common)
        if stage == "CANCELED" and self._cancel_marker(handle.job_id).exists():
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, **common)
        if timed_out and stage in ("ERROR", "CANCELED"):
            return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, **common)
        if stage == "CANCELED":
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, **common)
        if stage in ("ERROR", "DELETED"):
            return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, **common)
        return JobStatus(state=JobState.PENDING, **common)

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        storage = await asyncio.to_thread(self.storage)
        found: dict[str, bytes] = {}
        for name in names:
            try:
                found[name] = await storage.get(f"{handle.data['prefix']}/{name}")
            except FileNotFoundError:
                pass
        return found

    async def logs(self, handle: JobHandle) -> str:
        def _fetch() -> str:
            lines = self.api.fetch_job_logs(job_id=handle.provider_job_id, namespace=handle.data.get("namespace"))
            return "\n".join(str(line).rstrip("\n") for line in lines)

        return await asyncio.to_thread(_fetch)

    async def cancel(self, handle: JobHandle) -> None:
        if (await self.status(handle)).state.is_terminal:
            return
        marker = self._cancel_marker(handle.job_id)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        await asyncio.to_thread(self.api.cancel_job, job_id=handle.provider_job_id, namespace=handle.data.get("namespace"))

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        storage = await asyncio.to_thread(self.storage)
        await storage.delete_prefix(handle.data["prefix"])
        self._cancel_marker(handle.job_id).unlink(missing_ok=True)


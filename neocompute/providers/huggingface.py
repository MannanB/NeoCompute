"""Hugging Face Jobs provider.

Jobs run any Docker image with a command, billed per minute on the chosen
hardware flavor. There is no free tier: the Hub requires a positive credit
balance, and the monthly compute credits of PRO, Team and Enterprise plans
count toward it (https://huggingface.co/docs/hub/jobs-pricing). Offers are
therefore paid, and ``free_only`` rejects them, unless you set
``monthly_credits_usd`` to your plan's included credit. That allowance is
tracked locally, because the Hub does not report the balance.

A job's files travel through your home. It runs a bootstrap script in
``python:<version>`` that installs the requirements, fetches the runtime and
job files, runs the worker and uploads ``result.pkl``. The home's credentials
reach the job as encrypted job secrets. Source-volume builds are cached in a
private bucket, ``<namespace>/neocompute``.

Options: ``namespace``, ``image``, ``monthly_credits_usd`` (0), ``max_concurrency`` (8), ``token``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import time
from typing import Any

from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.providers._remote import HomeProvider, Shipment
from neocompute.providers.base import ProviderStore
from neocompute.storage import Storage

QUOTA_NAME = "hf_credits"
_UNIT_HOURS = {"second": 3600.0, "minute": 60.0, "hour": 1.0}
_HARDWARE_TTL = 3600.0


def _number(text: str | None) -> float | None:
    match = re.search(r"[\d.]+", text or "")
    return float(match.group()) if match else None


class HuggingFaceProvider(HomeProvider):
    name = "huggingface"
    label = "Hugging Face"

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
        super().__init__(root, storage, max_concurrency)
        self._store_storage = store_storage
        self.namespace = namespace
        self.image = image
        self.monthly_credits_usd = monthly_credits_usd
        self.token = token
        self._api = api
        self._hardware: tuple[float, list[ComputeOffer]] | None = None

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

    def volume_storage(self) -> Storage:
        """The private bucket ``<namespace>/neocompute`` (volumes go under ``volumes/``)."""
        from neocompute.storage.huggingface import HuggingFaceStorage

        return HuggingFaceStorage.for_bucket(f"{self._namespace()}/neocompute", token=self.token)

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
            registry_images=True,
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
        return [QuotaPolicy(name=QUOTA_NAME, limit=self.monthly_credits_usd, period="monthly")]

    # Job lifecycle

    def start(self, workload: Workload, job_id: str, offer: ComputeOffer, shipment: Shipment) -> tuple[str, dict[str, Any]]:
        info = self.api.run_job(
            image=workload.image.base_image or self.image or f"python:{shipment.python_version}",
            command=["python", "-c", shipment.script],
            env={"PYTHONUNBUFFERED": "1"},
            secrets=shipment.secrets,
            flavor=offer.name,
            timeout=workload.resources.timeout,
            labels={"neocompute-job": job_id},
            namespace=self.namespace,
        )
        return info.id, {"namespace": self.namespace, "flavor": offer.name, "url": getattr(info, "url", None)}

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
        if stage == "CANCELED" and self._cancelled(handle):
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, **common)
        if timed_out and stage in ("ERROR", "CANCELED"):
            return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, **common)
        if stage == "CANCELED":
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, **common)
        if stage in ("ERROR", "DELETED"):
            return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, **common)
        return JobStatus(state=JobState.PENDING, **common)

    async def logs(self, handle: JobHandle) -> str:
        def _fetch() -> str:
            lines = self.api.fetch_job_logs(job_id=handle.provider_job_id, namespace=handle.data.get("namespace"))
            return "\n".join(str(line).rstrip("\n") for line in lines)

        return await asyncio.to_thread(_fetch)

    def stop(self, handle: JobHandle) -> None:
        self.api.cancel_job(job_id=handle.provider_job_id, namespace=handle.data.get("namespace"))

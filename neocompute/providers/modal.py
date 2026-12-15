"""Modal provider, built on the native Python SDK.

For each distinct environment (Python version, packages, GPU, CPU, memory,
timeout, secrets, neocompute version) a small app named
``neocompute-<hash>`` is deployed once. It holds one function,
``neocompute.runtime.modal_entry.run``. Deployed apps scale to zero, so
idle ones cost nothing. Each call spawns that function with the job bundle
as its argument, and the returned ``FunctionCall`` id makes the job
reattachable from any process.

Prices come from the workspace's live billing rates. The monthly free
credit (default $30, the Starter plan amount) is a quota. Usage comes from
the workspace billing summary: metered cost minus free-storage and egress
allowances. If anything was billed this month, the credit is treated as
used up. Neither Modal's billing API nor its docs say how far billing data
lags, so jobs that finished recently are counted twice.

Options: ``monthly_credits_usd`` (30), ``environment``, ``max_concurrency``
(10, the Starter plan's GPU concurrency), ``app_prefix``.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import pickle
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.providers.base import Provider, ProviderStore

if TYPE_CHECKING:
    from neocompute.config import Config
    from neocompute.storage import Storage

MAX_TIMEOUT = 24 * 3600
QUOTA_NAME = "modal_credits"

# Billing-rate key suffix -> (Modal gpu argument, offer type, VRAM GB per GPU, allowed counts)
_GPUS: dict[str, tuple[str, str, float, tuple[int, ...]]] = {
    "t4": ("T4", "T4", 16, (1, 2, 4, 8)),
    "l4": ("L4", "L4", 24, (1, 2, 4, 8)),
    "a10g": ("A10", "A10G", 24, (1, 2, 4)),
    "a100_40gb": ("A100-40GB", "A100-40GB", 40, (1, 2, 4, 8)),
    "a100_80gb": ("A100-80GB", "A100-80GB", 80, (1, 2, 4, 8)),
    "l40s": ("L40S", "L40S", 48, (1, 2, 4, 8)),
    "h100": ("H100", "H100", 80, (1, 2, 4, 8)),
    "h200": ("H200", "H200", 141, (1, 2, 4, 8)),
    "b200": ("B200", "B200", 180, (1, 2, 4, 8)),
    "rtx6000": ("RTX-PRO-6000", "RTX-PRO-6000", 96, (1, 2, 4, 8)),
}
_RATES_TTL = 3600.0
_USAGE_TTL = 300.0


STORE_VOLUME = "neocompute-store"
STORE_PATH = "/neocompute-store"
VOLUMES_VOLUME = "neocompute-volumes"


def _status_json(status: JobStatus) -> str:
    return status.model_dump_json()


class ModalProvider(Provider):
    name = "modal"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        monthly_credits_usd: float = 30.0,
        environment: str | None = None,
        max_concurrency: int = 10,
        app_prefix: str = "neocompute",
    ) -> None:
        self.root = Path(root).expanduser().absolute()
        self.calls_dir = self.root / "calls"
        self.monthly_credits_usd = monthly_credits_usd
        self.environment = environment
        self.max_concurrency = max_concurrency
        self.app_prefix = app_prefix
        self._rates: tuple[float, dict[str, float]] | None = None
        self._usage: tuple[float, dict[str, float]] | None = None
        self._functions: dict[str, Any] = {}
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> ModalProvider:
        return cls(options.pop("root", config.state_dir / "modal"), **options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if importlib.util.find_spec("modal") is None:
            return "not installed (pip install 'neocompute[modal]')"
        if os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET"):
            return None
        config_path = Path(os.environ.get("MODAL_CONFIG_PATH", "~/.modal.toml")).expanduser()
        if not config_path.exists():
            return "no credentials (run `modal token new`)"
        return None

    # Discovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=True,
            registry_images=True,
            max_timeout=MAX_TIMEOUT,
            max_concurrency=self.max_concurrency,
        )

    async def store(self) -> ProviderStore:
        """A Modal Volume (v2) mounted in every neocompute function; reachable only from jobs."""
        return ProviderStore(url=STORE_PATH, local=True)

    def volume_storage(self) -> Storage:
        """The Modal Volume ``neocompute-volumes``, through Modal's API."""
        from neocompute.storage.modal import ModalStorage

        options = {"environment_name": self.environment} if self.environment else {}
        return ModalStorage(f"modal://{VOLUMES_VOLUME}", **options)

    async def _billing_rates(self) -> dict[str, float]:
        if self._rates is None or time.monotonic() - self._rates[0] > _RATES_TTL:
            import modal

            rates = await modal.Workspace.from_context().billing.rates.aio()
            self._rates = (time.monotonic(), {k: float(v) for k, v in rates.items()})
        return self._rates[1]

    async def offers(self) -> list[ComputeOffer]:
        rates = await self._billing_rates()
        common = dict(
            provider=self.name,
            cpu=64.0,
            memory_gb=336.0,
            cpu_price_per_hour=rates.get("cpu_hour_cost", 0.0),
            memory_price_per_gb_hour=rates.get("mem_gib_hour_cost", 0.0),
            quota=QUOTA_NAME if self.monthly_credits_usd > 0 else None,
            max_timeout=MAX_TIMEOUT,
        )
        offers = [ComputeOffer(name="cpu", price_per_hour=0.0, **common)]
        for key, (gpu_arg, gpu_type, vram, counts) in _GPUS.items():
            rate = rates.get(f"gpu_hour_cost_{key}")
            if rate is None:
                continue
            for count in counts:
                offers.append(
                    ComputeOffer(
                        name=gpu_arg if count == 1 else f"{gpu_arg}:{count}",
                        gpu=GPUOffer(type=gpu_type, count=count, vram_gb=vram),
                        price_per_hour=rate * count,
                        **common,
                    )
                )
        return offers

    def quota_policies(self) -> list[QuotaPolicy]:
        if self.monthly_credits_usd <= 0:
            return []
        return [
            QuotaPolicy(
                name=QUOTA_NAME,
                limit=self.monthly_credits_usd,
                period="monthly",
                reporting_lag_seconds=6 * 3600,
            )
        ]

    async def _billing_summary(self) -> dict[str, float]:
        """This month's workspace billing summary, cached for ``_USAGE_TTL``."""
        if self._usage is None or time.monotonic() - self._usage[0] > _USAGE_TTL:
            import modal

            summary = await modal.Workspace.from_context().billing.summary.aio()
            adjustments = {k: float(v) for k, v in summary.adjustments.items()}
            allowances = sum(v for k, v in adjustments.items() if k not in ("Credits", "Plan Cost") and v < 0)
            self._usage = (
                time.monotonic(),
                {
                    "used_usd": max(0.0, float(summary.metered_cost) + allowances),
                    "credits_usd": max(0.0, -adjustments.get("Credits", 0.0)),
                    "billed_usd": max(0.0, float(summary.billed_cost)),
                },
            )
        return self._usage[1]

    async def live_usage(self) -> dict[str, float]:
        if self.monthly_credits_usd <= 0:
            return {}
        billing = await self._billing_summary()
        used = billing["used_usd"]
        if billing["billed_usd"] > 0:
            used = max(used, self.monthly_credits_usd)  # already paying: the free credit is gone
        return {QUOTA_NAME: used}

    async def billing(self) -> dict[str, float] | None:
        return await self._billing_summary()

    # Deployment

    def _app_name(self, workload: Workload, offer: ComputeOffer) -> str:
        res = workload.resources
        key = {
            "python": workload.image.python_version,
            "requirements": bundle.requirements(workload),
            "gpu": offer.name if offer.gpu else None,
            "cpu": res.cpu,
            "memory": res.memory_gb,
            "limits": [res.cpu_limit, res.memory_limit_gb],
            "image": [workload.image.base_image, workload.image.apt_packages, workload.image.commands, workload.image.use_uv],
            "timeout": res.timeout,
            "secrets": hashlib.sha256(json.dumps(sorted(workload.secrets.items())).encode()).hexdigest(),
            "runtime": bundle.runtime_digest(),
            "store": STORE_VOLUME,
        }
        digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:12]
        return f"{self.app_prefix}-{digest}"

    def _lock(self, name: str) -> asyncio.Lock:
        key = (id(asyncio.get_running_loop()), name)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    async def _function(self, workload: Workload, offer: ComputeOffer) -> Any:
        import modal

        name = self._app_name(workload, offer)
        if name in self._functions:
            return self._functions[name]
        async with self._lock(name):
            if name not in self._functions:
                fn = modal.Function.from_name(name, "run", environment_name=self.environment)
                try:
                    await fn.hydrate.aio()
                except modal.exception.NotFoundError:
                    fn = await self._deploy(name, workload, offer)
                self._functions[name] = fn
        return self._functions[name]

    @staticmethod
    def _image(workload: Workload) -> Any:
        """The Modal image for ``workload``: built once by Modal and cached."""
        import modal

        spec = workload.image
        if spec.base_image:
            image = modal.Image.from_registry(spec.base_image, add_python=spec.python_version)
        else:
            image = modal.Image.debian_slim(python_version=spec.python_version)
        if spec.apt_packages:
            image = image.apt_install(*spec.apt_packages)
        if spec.commands:
            image = image.run_commands(*spec.commands)
        install = image.uv_pip_install if spec.use_uv else image.pip_install
        return install(*bundle.requirements(workload)).add_local_python_source("neocompute")

    def _function_options(self, workload: Workload, offer: ComputeOffer) -> dict[str, Any]:
        import modal

        res = workload.resources
        if res.memory_limit_gb:
            memory: Any = (int((res.memory_gb or 0.125) * 1024), int(res.memory_limit_gb * 1024))
        else:
            memory = int(res.memory_gb * 1024) if res.memory_gb else None
        return {
            "image": self._image(workload),
            "gpu": offer.name if offer.gpu else None,
            "cpu": (res.cpu or 0.125, res.cpu_limit) if res.cpu_limit else res.cpu,
            "memory": memory,
            "timeout": res.timeout,
            "secrets": [modal.Secret.from_dict(workload.secrets)] if workload.secrets else [],
            "volumes": {
                STORE_PATH: modal.Volume.from_name(STORE_VOLUME, create_if_missing=True, version=2, environment_name=self.environment)
            },
        }

    async def _deploy(self, name: str, workload: Workload, offer: ComputeOffer) -> Any:
        import modal

        from neocompute.runtime import modal_entry

        app = modal.App(name)
        app.function(**self._function_options(workload, offer), serialized=True, name="run")(modal_entry.run)
        await app.deploy.aio(name=name, environment_name=self.environment)
        fn = modal.Function.from_name(name, "run", environment_name=self.environment)
        await fn.hydrate.aio()
        return fn

    # Job lifecycle

    def _paths(self, job_id: str) -> tuple[Path, Path, Path]:
        return (
            self.calls_dir / f"{job_id}.result.pkl",
            self.calls_dir / f"{job_id}.status.json",
            self.calls_dir / f"{job_id}.cancelled",
        )

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        fn = await self._function(workload, offer)
        files = await asyncio.to_thread(bundle.job_files, workload)
        call = await fn.spawn.aio(files, list(workload.outputs))
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=call.object_id,
            function=workload.name,
            data={"app": self._app_name(workload, offer), "offer": offer.name, "timeout": workload.resources.timeout},
        )

    def _finish(self, job_id: str, status: JobStatus, result: dict[str, Any] | None = None) -> JobStatus:
        result_path, status_path, _ = self._paths(job_id)
        self.calls_dir.mkdir(parents=True, exist_ok=True)
        if result is not None:
            result_path.write_bytes(pickle.dumps(result))
        status_path.write_text(_status_json(status), encoding="utf-8")
        return status

    async def status(self, handle: JobHandle) -> JobStatus:
        import modal

        _, status_path, cancel_path = self._paths(handle.job_id)
        if status_path.exists():
            return JobStatus.model_validate_json(status_path.read_text(encoding="utf-8"))
        call = modal.FunctionCall.from_id(handle.provider_job_id)
        try:
            result = await call.get.aio(timeout=0)
        except modal.exception.FunctionTimeoutError:
            return self._finish(handle.job_id, JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, message="timed out"))
        except modal.exception.OutputExpiredError:  # subclass of modal's TimeoutError: must come first
            return self._finish(
                handle.job_id,
                JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message="Modal no longer holds this result"),
            )
        except (TimeoutError, modal.exception.TimeoutError):
            if cancel_path.exists():
                return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED)
            return JobStatus(state=JobState.RUNNING)
        except modal.exception.InputCancellation:
            return self._finish(handle.job_id, JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED))
        except Exception as exc:
            if cancel_path.exists() or "cancel" in str(exc).lower():
                return self._finish(handle.job_id, JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED))
            return self._finish(
                handle.job_id,
                JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message=f"{type(exc).__name__}: {exc}"),
            )
        code = int(result["exit_code"])
        if code == 0:
            status = JobStatus(state=JobState.SUCCEEDED, exit_code=0)
        else:
            failure = FailureKind.APPLICATION if code == 1 else FailureKind.INFRASTRUCTURE
            status = JobStatus(state=JobState.FAILED, failure=failure, exit_code=code)
        return self._finish(handle.job_id, status, result)

    def _result(self, job_id: str) -> dict[str, Any] | None:
        path = self._paths(job_id)[0]
        return pickle.loads(path.read_bytes()) if path.exists() else None

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        result = self._result(handle.job_id)
        if result is None:
            await self.status(handle)
            result = self._result(handle.job_id) or {"outputs": {}}
        return {k: v for k, v in result["outputs"].items() if k in names}

    async def logs(self, handle: JobHandle) -> str:
        result = self._result(handle.job_id)
        if result is not None:
            return result["logs"]
        import modal

        try:
            call = modal.FunctionCall.from_id(handle.provider_job_id)
            return "".join([entry.message async for entry in call.logs.tail.aio(entries=500)])
        except Exception:
            return ""

    async def cancel(self, handle: JobHandle) -> None:
        import modal

        if (await self.status(handle)).state.is_terminal:
            return
        _, _, cancel_path = self._paths(handle.job_id)
        self.calls_dir.mkdir(parents=True, exist_ok=True)
        cancel_path.touch()
        await modal.FunctionCall.from_id(handle.provider_job_id).cancel.aio(terminate_containers=True)
        self._finish(handle.job_id, JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED))

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        for path in self._paths(handle.job_id):
            path.unlink(missing_ok=True)

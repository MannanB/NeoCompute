"""Kaggle provider: runs each job as a private script kernel.

Kaggle gives free CPU sessions and a weekly GPU allowance (about 30 hours,
on two T4s since the P100 was retired). Each job pushes a private script
kernel named ``neocompute-<job_id>``. The bootstrap script carries the
whole job inline: runtime zip, payload and code mounts. Kaggle runs it and
keeps ``/kaggle/working/result.pkl`` as the kernel output.

Limits, stated explicitly:

* The Python version is Kaggle's, not ours. By-value pickles need the same
  minor version, so ``python_version`` (default ``"3.12"``) must match the
  client's or the job is rejected before submission. The script checks it
  again at startup.
* No cancellation: the public API cancels by kernel session id, and a push
  does not return one. ``cleanup`` deletes the kernel.
* No secrets: Kaggle secrets can only be set in the web UI, and putting
  credentials in kernel source is unsafe.
* The GPU allowance is not exposed by the API, so it is tracked locally over
  a rolling 7 days. That never undercounts against Kaggle's weekly reset,
  but only sees jobs neocompute ran. Lower ``gpu_hours_per_week`` if you use
  Kaggle GPUs by hand too.
* Installing packages needs internet access, which Kaggle allows only for
  phone-verified accounts.

Options: ``python_version``, ``gpu_hours_per_week`` (30), ``max_concurrency``
(2), ``enable_internet`` (True), ``accelerator`` ("NvidiaTeslaT4"),
``gpu_count`` (2), ``max_session_hours`` (12), ``max_script_bytes`` (1 MB).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError, UnsupportedCapabilityError
from neocompute.providers.base import Provider
from neocompute.runtime import bootstrap

if TYPE_CHECKING:
    from neocompute.config import Config

log = logging.getLogger("neocompute.kaggle")

QUOTA_NAME = "kaggle_gpu"
SCRIPT_FILE = "neocompute_job.py"
OUTPUT_DIR = "/kaggle/working"
WORK_DIR = "/kaggle/tmp/neocompute"


def _credentials_present() -> bool:
    if os.environ.get("KAGGLE_API_TOKEN") or (os.environ.get("KAGGLE_USERNAME") and os.environ.get("KAGGLE_KEY")):
        return True
    dirs = [os.environ.get("KAGGLE_CONFIG_DIR"), "~/.kaggle", os.path.join(os.environ.get("XDG_CONFIG_HOME", "~/.config"), "kaggle")]
    for d in filter(None, dirs):
        base = Path(d).expanduser()
        if any((base / f).exists() for f in ("kaggle.json", "access_token", "access_token.txt")):
            return True
    return False


class KaggleProvider(Provider):
    name = "kaggle"

    def __init__(
        self,
        *,
        python_version: str = "3.12",
        gpu_hours_per_week: float = 30.0,
        max_concurrency: int = 2,
        enable_internet: bool = True,
        accelerator: str = "NvidiaTeslaT4",
        gpu_count: int = 2,
        max_session_hours: float = 12.0,
        max_script_bytes: int = 1_000_000,
        output_dir: str = OUTPUT_DIR,
        work_dir: str = WORK_DIR,
        api: Any = None,
    ) -> None:
        self.python_version = python_version
        self.gpu_hours_per_week = gpu_hours_per_week
        self.max_concurrency = max_concurrency
        self.enable_internet = enable_internet
        self.accelerator = accelerator
        self.gpu_count = gpu_count
        self.max_timeout = int(max_session_hours * 3600)
        self.max_script_bytes = max_script_bytes
        self.output_dir = output_dir
        self.work_dir = work_dir
        self._api = api
        self._username: str | None = None

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> KaggleProvider:
        return cls(**options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if importlib.util.find_spec("kaggle") is None:
            return "not installed (pip install 'neocompute[kaggle]')"
        if not _credentials_present():
            return "no credentials (run `ncpt login kaggle`)"
        return None

    def _client(self) -> Any:
        if self._api is None:
            from kaggle.api.kaggle_api_extended import KaggleApi

            api = KaggleApi()
            try:
                api.authenticate()
            except SystemExit as exc:  # the SDK calls exit(1) when it finds no credentials
                raise ConfigError(
                    "Kaggle credentials not found (run `ncpt login kaggle` or set KAGGLE_API_TOKEN)"
                ) from exc
            self._api = api
        return self._api

    def _user(self) -> str:
        if self._username is None:
            username = self._client().get_config_value("username")
            if not username:
                raise InfrastructureError("Kaggle credentials did not resolve to a username")
            self._username = username
        return self._username

    # Discovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=True,
            custom_images=self.enable_internet,
            code_mounts=True,
            volumes=True,  # source volumes, rebuilt each job; writable ones need secrets Kaggle cannot take
            secrets=False,
            cancellation=False,
            logs=True,
            quota_discovery=False,
            max_timeout=self.max_timeout,
            max_concurrency=self.max_concurrency,
            notes=(f"Fixed Python {self.python_version}", "GPU allowance tracked locally"),
        )

    async def offers(self) -> list[ComputeOffer]:
        common = dict(provider=self.name, cpu=4.0, price_per_hour=0.0, max_timeout=self.max_timeout)
        return [
            ComputeOffer(name="cpu", memory_gb=30.0, **common),
            ComputeOffer(
                name=self.accelerator,
                gpu=GPUOffer(type="T4", count=self.gpu_count, vram_gb=16.0),
                memory_gb=29.0,
                quota=QUOTA_NAME,
                **common,
            ),
        ]

    def quota_policies(self) -> list[QuotaPolicy]:
        return [QuotaPolicy(name=QUOTA_NAME, unit="gpu_hours", limit=self.gpu_hours_per_week, period="rolling_7d")]

    def validate(self, workload: Workload) -> None:
        wanted = ".".join(workload.image.python_version.split(".")[:2])
        if wanted != self.python_version:
            raise UnsupportedCapabilityError(
                f"Kaggle runs Python {self.python_version} but this job needs Python {wanted} "
                f"(by-value pickles need matching versions)"
            )
        super().validate(workload)

    # Job lifecycle

    def _slug(self, job_id: str) -> str:
        return f"neocompute-{job_id}".lower()

    def render_script(self, workload: Workload) -> str:
        return bootstrap.render(
            python_version=workload.image.python_version,
            requirements=bundle.requirements(workload),
            runtime=bundle.runtime_archive(),
            runtime_sha256=bundle.runtime_digest(),
            files=bundle.job_files(workload),
            work_dir=self.work_dir,
            output_dir=self.output_dir,
        )

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        script = await asyncio.to_thread(self.render_script, workload)
        if len(script) > self.max_script_bytes:
            raise UnsupportedCapabilityError(
                f"Kaggle job script is {len(script)} bytes, over the {self.max_script_bytes}-byte limit; "
                "shrink the arguments or code mounts"
            )
        user = await asyncio.to_thread(self._user)
        slug = self._slug(job_id)
        use_gpu = offer.gpu is not None
        metadata = {
            "id": f"{user}/{slug}",
            "title": slug,
            "code_file": SCRIPT_FILE,
            "language": "python",
            "kernel_type": "script",
            "is_private": True,
            "enable_gpu": use_gpu,
            "enable_tpu": False,
            "enable_internet": self.enable_internet,
            "dataset_sources": [],
            "competition_sources": [],
            "kernel_sources": [],
            "model_sources": [],
        }

        def _push() -> Any:
            with tempfile.TemporaryDirectory(prefix="neocompute-kaggle-") as folder:
                Path(folder, SCRIPT_FILE).write_text(script, encoding="utf-8")
                Path(folder, "kernel-metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
                return self._client().kernels_push(
                    folder,
                    timeout=str(workload.resources.timeout),
                    acc=self.accelerator if use_gpu else None,
                )

        response = await asyncio.to_thread(_push)
        error = getattr(response, "error", None)
        if error:
            raise InfrastructureError(f"Kaggle rejected the kernel: {error}", job_id=job_id)
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=f"{user}/{slug}",
            function=workload.name,
            data={"gpu": use_gpu, "url": getattr(response, "url", None), "timeout": workload.resources.timeout},
        )

    async def status(self, handle: JobHandle) -> JobStatus:
        response = await asyncio.to_thread(self._client().kernels_status, handle.provider_job_id)
        raw = getattr(response, "status", None)
        name = str(getattr(raw, "name", raw) or "").upper()
        message = getattr(response, "failure_message", None) or None
        if name in ("QUEUED", "NEW_SCRIPT", ""):
            return JobStatus(state=JobState.PENDING, message=message)
        if name == "RUNNING":
            return JobStatus(state=JobState.RUNNING)
        if name == "COMPLETE":
            return JobStatus(state=JobState.SUCCEEDED, exit_code=0, min_runtime_seconds=await self._run_seconds(handle))
        if name in ("CANCEL_REQUESTED", "CANCEL_ACKNOWLEDGED"):
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, message=message,
                             min_runtime_seconds=await self._run_seconds(handle))  # fmt: skip
        if name == "ERROR":
            timed_out = bool(message and re.search(r"time(d)?[ -]?out|exceeded", message, re.I))
            failure = FailureKind.TIMEOUT if timed_out else FailureKind.INFRASTRUCTURE
            return JobStatus(state=JobState.FAILED, failure=failure, message=message, min_runtime_seconds=await self._run_seconds(handle))
        return JobStatus(state=JobState.PENDING, message=f"unknown Kaggle status {name}")

    async def _run_seconds(self, handle: JobHandle) -> float | None:
        """At least how long the kernel ran, from its log: each entry's ``time`` counts seconds from the
        kernel's start, so time spent queued isn't included (a silent tail after the last line is).
        ``None`` if the log can't be read."""
        try:
            raw = await asyncio.to_thread(self._client().kernels_logs, handle.provider_job_id)
            entries = json.loads(raw)
        except (Exception, SystemExit) as exc:  # display and quota accounting only; never fail a status
            log.debug("Could not read the run time of %s: %s", handle.job_id, exc)
            return None
        times = [float(e["time"]) for e in entries if isinstance(e, dict) and isinstance(e.get("time"), (int, float))] if isinstance(entries, list) else []
        return max(times) if times else None

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        def _download() -> dict[str, bytes]:
            pattern = "^(" + "|".join(re.escape(n) for n in names) + ")$"
            with tempfile.TemporaryDirectory(prefix="neocompute-kaggle-out-") as folder:
                self._client().kernels_output(handle.provider_job_id, path=folder, file_pattern=pattern, force=True, quiet=True)
                found = {}
                for name in names:
                    path = Path(folder, name)
                    if path.is_file():
                        found[name] = path.read_bytes()
                return found

        return await asyncio.to_thread(_download)

    async def logs(self, handle: JobHandle) -> str:
        raw = await asyncio.to_thread(self._client().kernels_logs, handle.provider_job_id)
        try:
            entries = json.loads(raw)
        except (TypeError, ValueError):
            return raw or ""
        if isinstance(entries, list):
            return "".join(str(e.get("data", "")) for e in entries if isinstance(e, dict))
        return raw

    async def cancel(self, handle: JobHandle) -> None:
        if (await self.status(handle)).state.is_terminal:
            return
        raise UnsupportedCapabilityError(
            f"Kaggle jobs cannot be cancelled through the API; stop it at https://www.kaggle.com/code/{handle.provider_job_id}"
        )

    async def cleanup(self, handle: JobHandle) -> None:
        await asyncio.to_thread(self._client().kernels_delete, handle.provider_job_id, True)


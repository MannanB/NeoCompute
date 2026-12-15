"""What every provider that moves its jobs through your home has in common.

``HomeProvider`` ships a job: it uploads the workload's files and the
neocompute runtime to the home, renders the bootstrap script that fetches
them, and hands both to the provider's ``start``. Results come back the same
way. A subclass says how to start a job, stop it, delete it and read its state.

``MachineProvider`` is for providers that only rent machines (Thunder, RunPod,
Vast.ai) and have no job of their own to ask about: the outcome comes from an
exit code, is recorded on this machine, and ends with the machine deleted,
which is what stops billing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from abc import abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import ComputeOffer
from neocompute.core.workload import Workload
from neocompute.errors import ComputeError, ConfigError, InfrastructureError, UnsupportedCapabilityError
from neocompute.providers.base import Provider
from neocompute.runtime import bootstrap
from neocompute.runtime.interrupt import EXIT_INTERRUPTED
from neocompute.storage import Storage, open_storage

if TYPE_CHECKING:
    from neocompute.config import Config

EXIT_TIMEOUT = 124
EXIT_WRONG_PYTHON = 3
"""The bootstrap's exit code when the machine's Python is not the client's."""


@dataclass(frozen=True)
class Shipment:
    """A job whose files are in the home, ready to start anywhere that can run ``script``."""

    prefix: str
    """Where in the home the job's files are."""
    url: str
    script: str
    """Python source that fetches the job, runs it and writes the result back."""
    python_version: str
    requirements: list[str]
    storage_options: dict[str, Any]
    env: dict[str, str] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict)

    @property
    def all_env(self) -> dict[str, str]:
        """Variables and secrets together, for providers that have no secrets of their own."""
        return {**self.env, **self.secrets}


class HomeProvider(Provider):
    label: ClassVar[str]
    """The provider's name for people: "RunPod"."""

    def __init__(self, root: str | os.PathLike[str], storage: Storage | None = None, max_concurrency: int | None = None) -> None:
        self.root = Path(root).expanduser().absolute()
        self.max_concurrency = max_concurrency
        self._storage = storage

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> HomeProvider:
        root = options.pop("root", config.state_dir / cls.name)
        storage = open_storage(config.home, **config.storage_options) if config.home else None
        return cls(root, storage=storage, **options)

    # The home

    def no_home(self) -> str | None:
        """Why jobs can't run here yet, or ``None``. Offers and prices don't need a home; jobs do."""
        if self._storage is None:
            return f"{self.label} needs a home to run jobs: run `ncpt home` with an s3://, gs:// or hf://buckets/ URL"
        reason = self._storage.reachable_from(self.name)
        return f"{self.label} can't reach the home: {reason}" if reason else None

    def storage(self) -> Storage:
        problem = self.no_home()
        if problem:
            raise ConfigError(problem)
        assert self._storage is not None
        return self._storage

    def validate(self, workload: Workload) -> None:
        super().validate(workload)
        problem = self.no_home()
        if problem:
            raise UnsupportedCapabilityError(problem)

    async def ship(self, workload: Workload, job_id: str) -> Shipment:
        """Upload everything the job needs; returns how to start it."""
        storage = self.storage()
        prefix = f"jobs/{job_id}"
        files = await asyncio.to_thread(bundle.job_files, workload)
        await asyncio.to_thread(storage._prepare)
        await asyncio.gather(*(storage.put(f"{prefix}/{name}", data) for name, data in files.items()))
        runtime = bundle.runtime_archive()
        digest = hashlib.sha256(runtime).hexdigest()
        runtime_key = f"blobs/{digest}.zip"  # named by content: uploaded once per neocompute version
        if not await storage.exists(runtime_key):
            await storage.put(runtime_key, runtime)
        requirements = bundle.requirements(workload, storage.remote_requirements())
        return Shipment(
            prefix=prefix,
            url=storage.url_for(prefix),
            script=bootstrap.render(
                python_version=workload.image.python_version,
                requirements=requirements,
                runtime_url=storage.url_for(runtime_key),
                runtime_sha256=digest,
                job_url=storage.url_for(prefix),
                storage_options=storage.remote_options(),
                setup=bundle.setup_spec(workload),
            ),
            python_version=workload.image.python_version,
            requirements=requirements,
            storage_options=storage.remote_options(),
            env={"PYTHONUNBUFFERED": "1", **workload.env},
            secrets={**storage.remote_secrets(), **workload.secrets},
        )

    # What a subclass provides (blocking; called in a thread)

    @abstractmethod
    def start(self, workload: Workload, job_id: str, offer: ComputeOffer, shipment: Shipment) -> tuple[str, dict[str, Any]]:
        """Start the job; returns the provider's id for it and anything else to keep in ``JobHandle.data``."""

    def stop(self, handle: JobHandle) -> None:
        """Ask the provider to stop the job."""

    def release(self, handle: JobHandle) -> None:
        """Delete what the provider still holds for a finished job."""

    # Job lifecycle

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        shipment = await self.ship(workload, job_id)
        try:
            ident, data = await asyncio.to_thread(self.start, workload, job_id, offer, shipment)
        except Exception as exc:
            await self.storage().delete_prefix(shipment.prefix)
            if isinstance(exc, ComputeError):
                raise
            raise InfrastructureError(f"{self.label} rejected the job: {exc}", job_id=job_id) from exc
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=ident,
            function=workload.name,
            data={"prefix": shipment.prefix, "timeout": workload.resources.timeout, "spot": offer.spot, **data},
        )

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        found: dict[str, bytes] = {}
        for name in names:
            try:
                found[name] = await self.storage().get(f"{handle.data['prefix']}/{name}")
            except FileNotFoundError:
                pass
        return found

    async def cancel(self, handle: JobHandle) -> None:
        if (await self.status(handle)).state.is_terminal:
            return
        self._write_state(handle.job_id, cancelled=True)
        await asyncio.to_thread(self.stop, handle)

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        await asyncio.to_thread(self.release, handle)
        await self.storage().delete_prefix(handle.data["prefix"])
        self._state_file(handle.job_id).unlink(missing_ok=True)

    # What this machine remembers about a job

    def _state_file(self, job_id: str) -> Path:
        return self.root / "jobs" / f"{job_id}.json"

    def _read_state(self, job_id: str) -> dict[str, Any]:
        path = self._state_file(job_id)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _write_state(self, job_id: str, **fields: Any) -> dict[str, Any]:
        state = {**self._read_state(job_id), **fields}
        path = self._state_file(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.touch(mode=0o600)  # may hold a job's environment
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)
        return state

    def _cancelled(self, handle: JobHandle) -> bool:
        return bool(self._read_state(handle.job_id).get("cancelled"))


class MachineProvider(HomeProvider):
    """``release`` deletes the machine; it must do nothing if the machine is already gone."""

    @abstractmethod
    async def live_log(self, handle: JobHandle) -> str:
        """The job's output so far, or ``""`` if it can't be read."""

    def _log_file(self, job_id: str) -> Path:
        return self.root / "logs" / f"{job_id}.log"

    async def finish(
        self, handle: JobHandle, state: Mapping[str, Any], exit_code: int | None, problem: str | None = None, lost: bool = False
    ) -> JobStatus:
        """Record the outcome, keep the log, and delete the machine (billing stops).

        ``lost``: the machine stopped or vanished by itself, which on spot means it was taken back.
        """
        runtime = time.time() - state["started_at"] if state.get("started_at") else None
        log = await self.live_log(handle)
        if log:
            path = self._log_file(handle.job_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(log, encoding="utf-8")
        outcome: dict[str, Any]
        if state.get("cancelled"):
            outcome = {"state": JobState.CANCELLED, "failure": FailureKind.CANCELLED}
        elif exit_code == 0:
            outcome = {"state": JobState.SUCCEEDED, "exit_code": 0}
        elif exit_code == EXIT_TIMEOUT:
            outcome = {"state": JobState.FAILED, "failure": FailureKind.TIMEOUT, "exit_code": exit_code, "message": problem or "timed out"}
        else:
            taken = bool(handle.data.get("spot")) and (exit_code == EXIT_INTERRUPTED or (exit_code is None and lost))
            if exit_code == EXIT_INTERRUPTED:
                problem = f"{self.label} stopped the machine"
            elif exit_code == EXIT_WRONG_PYTHON:
                problem = "the machine's Python does not match yours (set the 'image' option)"
            outcome = {
                "state": JobState.FAILED,
                "failure": FailureKind.PREEMPTED if taken else FailureKind.INFRASTRUCTURE,
                "exit_code": exit_code,
                "message": problem or f"exit code {exit_code}",
            }
        status = JobStatus(runtime_seconds=runtime, **outcome)
        await asyncio.to_thread(self.release, handle)
        self._write_state(handle.job_id, result=status.model_dump(mode="json"))
        return status

    async def logs(self, handle: JobHandle) -> str:
        saved = self._log_file(handle.job_id)
        return saved.read_text(encoding="utf-8") if saved.exists() else await self.live_log(handle)

    async def cancel(self, handle: JobHandle) -> None:
        if "result" not in self._read_state(handle.job_id):
            await self.finish(handle, self._write_state(handle.job_id, cancelled=True), None, "cancelled")

    async def cleanup(self, handle: JobHandle) -> None:
        await super().cleanup(handle)
        self._log_file(handle.job_id).unlink(missing_ok=True)

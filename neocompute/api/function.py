"""Decorated functions and their remote calls."""

from __future__ import annotations

import asyncio
import functools
import logging
import pickle
import sys
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Generic, ParamSpec, TypeVar

from neocompute._sync import run_sync
from neocompute.config import get_config
from neocompute.core import jobcontext
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import ResourceSpec
from neocompute.core.scheduler import get_scheduler
from neocompute.core.state import StateStore
from neocompute.core.workload import Workload, python_function_workload
from neocompute.errors import (
    FunctionTimeoutError,
    InfrastructureError,
    JobCancelledError,
    JobNotFoundError,
    NoEligibleOfferError,
    RemoteError,
    UnsupportedCapabilityError,
)
from neocompute.providers import AUTO, get_provider
from neocompute.providers.base import Provider
from neocompute.runtime import serialization
from neocompute.runtime.worker import RESULT_FILE

if TYPE_CHECKING:
    from neocompute.api.app import App
    from neocompute.api.image import Image
    from neocompute.api.volume import Volume

P = ParamSpec("P")
R = TypeVar("R")

_LOG_TAIL_LINES = 30
DEFAULT_MAP_CONCURRENCY = 16

log = logging.getLogger("neocompute")


def _add_note(exc: BaseException, note: str) -> None:
    if sys.version_info >= (3, 11):
        exc.add_note(note)


def _call_file(call_id: str) -> Path:
    return Path(get_config().state_dir) / "calls" / f"{call_id}.pkl"


def _save_call(call_id: str, workload: Workload, provider: str | None, max_attempts: int) -> None:
    """Keep what failover needs, so a new process can still move the call. Secrets are not written."""
    if max_attempts <= 1:
        return
    path = _call_file(call_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"workload": workload.model_copy(update={"secrets": {}}), "provider": provider, "max_attempts": max_attempts}
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(data))
    tmp.replace(path)


def _load_call(call_id: str) -> dict[str, Any] | None:
    try:
        return pickle.loads(_call_file(call_id).read_bytes())
    except FileNotFoundError:
        return None


class FunctionCall(Generic[R]):
    """A submitted function call, like a future. Rebuild one later with ``FunctionCall.from_id``.

    A call may take several attempts: after an infrastructure failure it is
    resubmitted to another offer (see ``Config.max_attempts``). ``call_id``
    stays the same across attempts; ``job_id`` names the current attempt.
    """

    def __init__(
        self,
        handle: JobHandle,
        provider: Provider,
        store: StateStore,
        *,
        call_id: str | None = None,
        workload: Workload | None = None,
        provider_spec: str | None = None,
        max_attempts: int = 1,
        attempt: int = 1,
    ) -> None:
        self.handle = handle
        self._provider = provider
        self._store = store
        self.call_id = call_id or handle.job_id
        self._workload = workload
        self._provider_spec = provider_spec
        self.max_attempts = max_attempts
        self.attempt = attempt
        self._outcome: tuple[bool, Any] | None = None
        self._checkpointed = False

    @property
    def job_id(self) -> str:
        return self.handle.job_id

    def __repr__(self) -> str:
        return f"FunctionCall(call_id={self.call_id!r}, job_id={self.job_id!r}, provider={self.handle.provider!r})"

    @classmethod
    def from_id(cls, call_or_job_id: str) -> FunctionCall[Any]:
        """Reattach to a call by its call id (its latest attempt) or by one job id."""
        scheduler = get_scheduler()
        store = scheduler.store
        if call_or_job_id.startswith("call-"):
            attempts = store.call_jobs(call_or_job_id)
            if not attempts:
                raise JobNotFoundError(call_or_job_id)
            record = attempts[-1]
        else:
            record = store.get_job(call_or_job_id)
        if record.handle is None:
            raise JobNotFoundError(
                f"Job {record.job_id} was never confirmed as submitted (state: {record.state.value})"
            )
        call_id = record.call_id or record.job_id
        saved = _load_call(call_id) or {}
        return cls(
            record.handle,
            get_provider(record.handle.provider, scheduler.config),
            store,
            call_id=call_id,
            workload=saved.get("workload"),
            provider_spec=saved.get("provider"),
            max_attempts=saved.get("max_attempts", 1),
            attempt=record.attempt,
        )

    async def get_async(self, timeout: float | None = None) -> R:
        """Wait for the result. Re-raises the function's exception if it failed.

        ``timeout`` limits only how long this call waits; the job keeps running.
        """
        while self._outcome is None:
            status = await self._provider.wait(self.handle, timeout=timeout, poll_interval=get_config().poll_interval)
            if not status.state.is_terminal:
                raise TimeoutError(f"Job {self.job_id} still {status.state.value} after {timeout}s")
            outcome = await self._resolve(status)
            if not outcome[0] and isinstance(outcome[1], InfrastructureError) and await self._failover(outcome[1]):
                continue
            self._outcome = outcome
            await self._finish(outcome)
        ok, value = self._outcome
        if ok:
            return value
        raise value

    def get(self, timeout: float | None = None) -> R:
        return run_sync(self.get_async(timeout))

    async def _failover(self, error: InfrastructureError) -> bool:
        """Resubmit after an infrastructure failure, avoiding every offer that failed this call."""
        if self._workload is None or self.attempt >= self.max_attempts:
            return False
        exclude = {(r.provider, r.offer.name) for r in self._store.call_jobs(self.call_id) if r.offer is not None}
        try:
            provider, handle = await get_scheduler().submit(
                self._workload,
                provider=self._provider_spec,
                call_id=self.call_id,
                attempt=self.attempt + 1,
                exclude=exclude,
            )
        except (NoEligibleOfferError, UnsupportedCapabilityError, InfrastructureError) as exc:
            _add_note(error, f"No failover after attempt {self.attempt} of {self.max_attempts}: {exc}")
            return False
        log.warning(
            "Call %s: attempt %d on %s failed (%s); attempt %d submitted as %s on %s",
            self.call_id,
            self.attempt,
            self.handle.provider,
            str(error).splitlines()[0],
            self.attempt + 1,
            handle.job_id,
            handle.provider,
        )
        self.handle, self._provider = handle, provider
        self.attempt += 1
        return True

    async def _finish(self, outcome: tuple[bool, Any]) -> None:
        _call_file(self.call_id).unlink(missing_ok=True)
        config = get_config()
        if outcome[0] and self._workload is not None:
            keys = jobcontext.volume_keys(self._workload, config)
            try:
                if keys and await self._provider.store() is not None:
                    self._store.record_volume_copies(keys, self._provider.name)
            except Exception as exc:
                log.debug("Could not record volumes kept by %s: %s", self._provider.name, exc)
        if outcome[0] and self._checkpointed and not config.keep_checkpoints:
            try:
                await jobcontext.delete_checkpoints(config, self._provider, self.call_id)
            except Exception as exc:
                log.debug("Could not delete checkpoints of %s: %s", self.call_id, exc)

    async def _resolve(self, status: JobStatus) -> tuple[bool, Any]:
        outputs: dict[str, bytes] = {}
        if status.state in (JobState.SUCCEEDED, JobState.FAILED):
            outputs = await self._provider.fetch_outputs(self.handle, [RESULT_FILE])
        raw = outputs.get(RESULT_FILE)
        result = serialization.loads(raw) if raw is not None else None
        self._checkpointed = bool(result and result.get("checkpointed"))

        if status.state is JobState.CANCELLED:
            outcome: tuple[bool, Any] = (False, JobCancelledError(f"Job {self.job_id} was cancelled", job_id=self.job_id))
        elif result is not None and result["ok"] and status.state is JobState.SUCCEEDED:
            outcome = (True, result["value"])
        elif result is not None and not result["ok"] and result["stage"] == "prepare":
            # The environment could not be set up (e.g. a mount could not be placed).
            status = status.model_copy(update={"state": JobState.FAILED, "failure": FailureKind.INFRASTRUCTURE})
            outcome = (
                False,
                InfrastructureError(
                    f"Job {self.job_id} could not prepare its environment: {result['exc_type']}: {result['message']}\n"
                    f"{result['traceback']}",
                    job_id=self.job_id,
                ),
            )
        elif result is not None and not result["ok"]:
            status = status.model_copy(update={"state": JobState.FAILED, "failure": FailureKind.APPLICATION})
            outcome = (False, self._application_error(result))
        elif status.failure is FailureKind.TIMEOUT:
            outcome = (False, FunctionTimeoutError(f"Job {self.job_id} timed out", job_id=self.job_id))
        else:
            # The worker never wrote a result: crash, kill, OOM or a broken environment.
            status = status.model_copy(update={"state": JobState.FAILED, "failure": FailureKind.INFRASTRUCTURE})
            tail = "\n".join((await self._provider.logs(self.handle)).splitlines()[-_LOG_TAIL_LINES:])
            detail = status.message or f"exit code {status.exit_code}"
            outcome = (
                False,
                InfrastructureError(
                    f"Job {self.job_id} on {self.handle.provider!r} ended without a result ({detail}).\n"
                    f"Last log lines:\n{tail}",
                    job_id=self.job_id,
                ),
            )
        self._store.update_status(self.job_id, status)
        return outcome

    def _application_error(self, result: dict[str, Any]) -> BaseException:
        note = f"Remote traceback (job {self.job_id}, stage {result['stage']}):\n{result['traceback']}"
        exc: BaseException | None = None
        if result.get("exception") is not None:
            try:
                exc = serialization.loads(result["exception"])
            except Exception:
                exc = None
        if not isinstance(exc, BaseException):
            return RemoteError(
                f"{result['exc_type']}: {result['message']}",
                exc_type=result["exc_type"],
                remote_traceback=result["traceback"],
                job_id=self.job_id,
            )
        if sys.version_info >= (3, 11):
            exc.add_note(note)
        return exc

    async def status_async(self) -> JobStatus:
        return await self._provider.status(self.handle)

    def status(self) -> JobStatus:
        return run_sync(self.status_async())

    async def cancel_async(self) -> None:
        await self._provider.cancel(self.handle)
        status = await self._provider.status(self.handle)
        self._store.update_status(self.job_id, status)

    def cancel(self) -> None:
        run_sync(self.cancel_async())

    async def logs_async(self) -> str:
        return await self._provider.logs(self.handle)

    def logs(self) -> str:
        return run_sync(self.logs_async())


class Function(Generic[P, R]):
    """A Python function that can run on a compute provider.

    Calling the object runs the function locally in this process;
    ``remote``, ``spawn`` and ``map`` run it on the provider.
    """

    def __init__(
        self,
        fn: Callable[P, R],
        *,
        app: App | None = None,
        image: Image | None = None,
        resources: ResourceSpec | None = None,
        volumes: Mapping[str, Volume] | None = None,
        env: Mapping[str, str] | None = None,
        provider: str | None = None,
        max_attempts: int | None = None,
    ) -> None:
        from neocompute.api.image import Image

        self._fn = fn
        self.app = app
        self.image = image or Image.python()
        self.resources = resources or ResourceSpec()
        self.volumes: dict[str, Volume] = dict(volumes or {})
        self._max_attempts = max_attempts
        self.env = {k: str(v) for k, v in (env or {}).items()}
        self._provider = provider
        functools.update_wrapper(self, fn)

    @property
    def provider_name(self) -> str:
        return self._provider or (self.app.provider if self.app else None) or get_config().provider

    @property
    def max_attempts(self) -> int:
        return self._max_attempts or get_config().max_attempts

    @property
    def tag(self) -> str:
        prefix = f"{self.app.name}." if self.app else ""
        return f"{prefix}{self._fn.__qualname__}"

    def __repr__(self) -> str:
        return f"Function({self.tag!r})"

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return self._fn(*args, **kwargs)

    def local(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return self._fn(*args, **kwargs)

    def _workload(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Workload:
        return python_function_workload(
            name=self.tag,
            fn=self._fn,
            args=args,
            kwargs=kwargs,
            resources=self.resources,
            image=self.image.spec,
            volumes=tuple(volume._mount(path) for path, volume in self.volumes.items()),
            env=self.env,
        )

    async def spawn_async(self, *args: P.args, **kwargs: P.kwargs) -> FunctionCall[R]:
        scheduler = get_scheduler()
        workload = self._workload(args, kwargs)
        call_id = jobcontext.new_call_id()
        attempts = self.max_attempts
        _save_call(call_id, workload, self.provider_name, attempts)
        try:
            provider, handle = await scheduler.submit(workload, provider=self.provider_name, call_id=call_id)
        except BaseException:
            _call_file(call_id).unlink(missing_ok=True)
            raise
        return FunctionCall(
            handle,
            provider,
            scheduler.store,
            call_id=call_id,
            workload=workload,
            provider_spec=self.provider_name,
            max_attempts=attempts,
        )

    def spawn(self, *args: P.args, **kwargs: P.kwargs) -> FunctionCall[R]:
        return run_sync(self.spawn_async(*args, **kwargs))

    async def remote_async(self, *args: P.args, **kwargs: P.kwargs) -> R:
        call = await self.spawn_async(*args, **kwargs)
        try:
            return await call.get_async()
        except asyncio.CancelledError:
            try:
                await call.cancel_async()
            except UnsupportedCapabilityError as exc:
                log.warning("Job %s keeps running: %s", call.job_id, exc)
            raise

    def remote(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return run_sync(self.remote_async(*args, **kwargs))

    async def map_async(
        self,
        *iterables: Iterable[Any],
        return_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> list[R | BaseException]:
        """Call the function once per item, keeping the input order.

        On the first failure (unless ``return_exceptions``), the calls still
        running are cancelled and the error is raised.
        """
        limit = max_concurrency
        if limit is None and self.provider_name != AUTO:
            limit = get_provider(self.provider_name).capabilities().max_concurrency
        limit = limit or DEFAULT_MAP_CONCURRENCY
        semaphore = asyncio.Semaphore(limit)

        async def one(args: tuple[Any, ...]) -> R:
            async with semaphore:
                return await self.remote_async(*args)

        tasks = [asyncio.ensure_future(one(args)) for args in zip(*iterables)]
        try:
            return await asyncio.gather(*tasks, return_exceptions=return_exceptions)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    def map(
        self,
        *iterables: Iterable[Any],
        return_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> list[R | BaseException]:
        return run_sync(
            self.map_async(*iterables, return_exceptions=return_exceptions, max_concurrency=max_concurrency)
        )

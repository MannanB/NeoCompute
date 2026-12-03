"""Decorated functions and their remote calls."""

from __future__ import annotations

import asyncio
import functools
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Generic, ParamSpec, TypeVar

from neocompute._sync import run_sync
from neocompute.config import get_config
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import ResourceSpec
from neocompute.core.scheduler import get_scheduler
from neocompute.core.state import StateStore
from neocompute.core.workload import VolumeMount, Workload, python_function_workload
from neocompute.errors import (
    FunctionTimeoutError,
    InfrastructureError,
    JobCancelledError,
    JobNotFoundError,
    RemoteError,
)
from neocompute.providers import get_provider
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


class FunctionCall(Generic[R]):
    """A submitted function call, like a future. Rebuild one later with ``FunctionCall.from_id``."""

    def __init__(self, handle: JobHandle, provider: Provider, store: StateStore) -> None:
        self.handle = handle
        self._provider = provider
        self._store = store
        self._outcome: tuple[bool, Any] | None = None

    @property
    def job_id(self) -> str:
        return self.handle.job_id

    def __repr__(self) -> str:
        return f"FunctionCall(job_id={self.job_id!r}, provider={self.handle.provider!r})"

    @classmethod
    def from_id(cls, job_id: str) -> FunctionCall[Any]:
        scheduler = get_scheduler()
        record = scheduler.store.get_job(job_id)
        if record.handle is None:
            raise JobNotFoundError(f"Job {job_id} was never confirmed as submitted (state: {record.state.value})")
        return cls(record.handle, get_provider(record.handle.provider, scheduler.config), scheduler.store)

    async def get_async(self, timeout: float | None = None) -> R:
        """Wait for the result. Re-raises the function's exception if it failed.

        ``timeout`` limits only how long this call waits; the job keeps running.
        """
        if self._outcome is None:
            status = await self._provider.wait(self.handle, timeout=timeout, poll_interval=get_config().poll_interval)
            if not status.state.is_terminal:
                raise TimeoutError(f"Job {self.job_id} still {status.state.value} after {timeout}s")
            self._outcome = await self._resolve(status)
        ok, value = self._outcome
        if ok:
            return value
        raise value

    def get(self, timeout: float | None = None) -> R:
        return run_sync(self.get_async(timeout))

    async def _resolve(self, status: JobStatus) -> tuple[bool, Any]:
        outputs: dict[str, bytes] = {}
        if status.state in (JobState.SUCCEEDED, JobState.FAILED):
            outputs = await self._provider.fetch_outputs(self.handle, [RESULT_FILE])
        raw = outputs.get(RESULT_FILE)
        result = serialization.loads(raw) if raw is not None else None

        if status.state is JobState.CANCELLED:
            outcome: tuple[bool, Any] = (False, JobCancelledError(f"Job {self.job_id} was cancelled", job_id=self.job_id))
        elif result is not None and result["ok"] and status.state is JobState.SUCCEEDED:
            outcome = (True, result["value"])
        elif result is not None and not result["ok"]:
            status = status.model_copy(update={"failure": FailureKind.APPLICATION})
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
    ) -> None:
        from neocompute.api.image import Image

        self._fn = fn
        self.app = app
        self.image = image or Image.python()
        self.resources = resources or ResourceSpec()
        self.volumes = tuple(VolumeMount(name=v.name, target=path) for path, v in (volumes or {}).items())
        self.env = {k: str(v) for k, v in (env or {}).items()}
        self._provider = provider
        functools.update_wrapper(self, fn)

    @property
    def provider_name(self) -> str:
        return self._provider or (self.app.provider if self.app else None) or get_config().provider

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
            volumes=self.volumes,
            env=self.env,
        )

    async def spawn_async(self, *args: P.args, **kwargs: P.kwargs) -> FunctionCall[R]:
        scheduler = get_scheduler()
        provider, handle = await scheduler.submit(self._workload(args, kwargs), provider=self.provider_name)
        return FunctionCall(handle, provider, scheduler.store)

    def spawn(self, *args: P.args, **kwargs: P.kwargs) -> FunctionCall[R]:
        return run_sync(self.spawn_async(*args, **kwargs))

    async def remote_async(self, *args: P.args, **kwargs: P.kwargs) -> R:
        call = await self.spawn_async(*args, **kwargs)
        try:
            return await call.get_async()
        except asyncio.CancelledError:
            await call.cancel_async()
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
        limit = max_concurrency or get_provider(self.provider_name).capabilities().max_concurrency or 16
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

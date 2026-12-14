"""Decorated functions: run here, or on a provider."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Generic, ParamSpec, TypeVar

from neocompute._sync import run_sync
from neocompute.config import get_config
from neocompute.core.resources import ResourceSpec
from neocompute.core.workload import Workload, python_function_workload
from neocompute.engine import jobcontext
from neocompute.engine.call import FunctionCall, call_file, save_call
from neocompute.engine.scheduler import get_scheduler
from neocompute.providers import AUTO, get_provider

if TYPE_CHECKING:
    from neocompute.api.app import App
    from neocompute.api.image import Image
    from neocompute.api.volume import Volume

P = ParamSpec("P")
R = TypeVar("R")

DEFAULT_MAP_CONCURRENCY = 16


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
        save_call(call_id, workload, self.provider_name, attempts)
        try:
            provider, handle = await scheduler.submit(workload, provider=self.provider_name, call_id=call_id)
        except BaseException:
            call_file(call_id).unlink(missing_ok=True)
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

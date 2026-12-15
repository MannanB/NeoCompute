"""Decorated functions: run here, or on a provider."""

from __future__ import annotations

import asyncio
import functools
import inspect
import threading
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Generic, ParamSpec, TypeVar

from neocompute._aio import with_aio
from neocompute._sync import run_sync
from neocompute.api.retries import Retries
from neocompute.api.secret import Secret, merge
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
    from neocompute.api.pool import PoolSettings
    from neocompute.api.volume import Volume

P = ParamSpec("P")
R = TypeVar("R")

DEFAULT_MAP_CONCURRENCY = 16
ENV_STREAM = "NEOCOMPUTE_STREAM"


class Function(Generic[P, R]):
    """A Python function that can run on a compute provider.

    Calling the object runs the function locally in this process;
    ``remote``, ``spawn``, ``map``, ``starmap`` and ``for_each`` run it on a provider.
    Every blocking method has an async form: ``f.remote.aio(...)`` (or ``f.remote_async(...)``).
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
        secrets: Sequence[Secret] = (),
        provider: str | None = None,
        max_attempts: int | None = None,
        retries: Retries | int | None = None,
        max_containers: int | None = None,
        pool: PoolSettings | None = None,
        name: str | None = None,
    ) -> None:
        from neocompute.api.image import Image

        self._fn = fn
        self.app = app
        self.image = image or Image.python()
        self.resources = resources or ResourceSpec()
        self.volumes: dict[str, Volume] = dict(volumes or {})
        self._max_attempts = max_attempts
        self.env = {k: str(v) for k, v in (env or {}).items()}
        self.secrets: list[Secret] = list(secrets)
        for secret in self.secrets:
            if not isinstance(secret, Secret):
                raise TypeError(f"secrets= takes nc.Secret objects, not {type(secret).__name__}")
        self.retries = Retries.coerce(retries)
        if max_containers is not None and max_containers < 1:
            raise ValueError("max_containers must be at least 1")
        self.max_containers = max_containers
        self.pool = pool
        self.schedule: Any = None
        """A ``nc.Cron`` or ``nc.Period``: run by ``ncpt schedule`` once deployed."""
        self.web: Any = None
        """For web endpoints: how the job serves (see ``neocompute.api.web``)."""
        self._provider = provider
        self._name = name or getattr(fn, "__qualname__", getattr(fn, "__name__", "function"))
        self._locks: dict[int, asyncio.Lock] = {}
        self._locks_guard = threading.Lock()
        functools.update_wrapper(self, fn)

    def __getstate__(self) -> dict[str, Any]:
        state = dict(self.__dict__)
        state["_locks"], state["_locks_guard"] = {}, None
        state.pop("_pool_key", None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)
        self._locks_guard = threading.Lock()

    @classmethod
    def from_name(cls, app_name: str, name: str, *, environment_name: str | None = None) -> Function[..., Any]:
        """A function of an app deployed to your home (``ncpt deploy``). See ``neocompute.api.deploy``."""
        from neocompute.api.deploy import function_from_name

        return function_from_name(app_name, name)

    lookup = from_name

    def hydrate(self) -> Function[P, R]:
        """For Modal compatibility: definitions here are always ready."""
        return self

    # Identity and settings

    @property
    def provider_name(self) -> str:
        return self._provider or (self.app.provider if self.app else None) or get_config().provider

    @property
    def max_attempts(self) -> int:
        return self._max_attempts or get_config().max_attempts

    @property
    def tag(self) -> str:
        prefix = f"{self.app.name}." if self.app else ""
        return f"{prefix}{self._name}"

    @property
    def is_generator(self) -> bool:
        return inspect.isgeneratorfunction(self._fn) or inspect.isasyncgenfunction(self._fn)

    def __repr__(self) -> str:
        return f"Function({self.tag!r})"

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return self._fn(*args, **kwargs)

    def local(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return self._fn(*args, **kwargs)

    def get_raw_f(self) -> Callable[P, R]:
        return self._fn

    def with_options(self, **options: Any) -> Function[P, R]:
        """A copy with other settings: ``f.with_options(gpu="A100", timeout=600)``. Takes ``App.function``'s arguments."""
        from neocompute.api.app import function_settings

        copy = type(self).__new__(type(self))
        copy.__setstate__(self.__getstate__())
        for key, value in function_settings(self, **options).items():
            setattr(copy, key, value)
        return copy

    # What runs

    def _pool_target(self) -> tuple[Any, bool]:
        """What a warm container runs, and whether it is a factory (see ``neocompute.runtime.pool``)."""
        return self._fn, False

    def _pool_input(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[str | None, tuple[Any, ...], dict[str, Any]]:
        return None, args, kwargs

    def _pool_identity(self) -> str:
        """Calls with the same identity share warm containers."""
        return self.tag

    def _target(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any]]:
        """The callable a job runs, with its arguments. Classes override this."""
        return self._fn, args, kwargs

    def _workload(self, args: tuple[Any, ...], kwargs: dict[str, Any], *, generator: bool = False) -> Workload:
        fn, args, kwargs = self._target(args, kwargs)
        env = dict(self.env)
        if generator:
            env[ENV_STREAM] = "1"
        return python_function_workload(
            name=self.tag,
            fn=fn,
            args=args,
            kwargs=kwargs,
            resources=self.resources,
            image=self.image.spec,
            volumes=tuple(volume._mount(path) for path, volume in self.volumes.items()),
            env=env,
            secrets=merge(self.secrets),
        )

    @property
    def _secret_names(self) -> tuple[str, ...]:
        return tuple(s.name for s in self.secrets if s.name is not None)

    def _lock(self) -> asyncio.Lock:
        key = id(asyncio.get_running_loop())
        with self._locks_guard:
            if key not in self._locks:
                self._locks[key] = asyncio.Lock()
            return self._locks[key]

    async def _wait_for_room(self) -> None:
        """With ``max_containers``: wait until fewer than that many jobs of this function are running."""
        if self.max_containers is None:
            return
        scheduler = get_scheduler()

        def live() -> list[Any]:
            return [r for r in scheduler.store.all_unfinished() if r.function == self.tag and r.handle is not None]

        while True:
            running = live()
            if len(running) >= self.max_containers:  # states change only when polled
                for record in running:
                    try:
                        status = await get_provider(record.provider, scheduler.config).status(record.handle)
                    except Exception:
                        continue
                    if status.state.is_terminal:
                        scheduler.store.update_status(record.job_id, status)
                running = live()
            if len(running) < self.max_containers:
                return
            await asyncio.sleep(scheduler.config.poll_interval)

    # One call

    async def spawn_async(self, *args: P.args, **kwargs: P.kwargs) -> FunctionCall[R]:
        if self.is_generator:
            raise TypeError(f"{self.tag} is a generator function: use remote_gen()")
        if self.pool is not None:
            return await self._pool().spawn_async(args, kwargs)  # type: ignore[no-any-return]
        return await self._spawn(self._workload(args, kwargs))

    async def _spawn(
        self, workload: Workload, *, max_attempts: int | None = None, retries: Retries | None | bool = True, gate: bool = True
    ) -> FunctionCall[Any]:
        scheduler = get_scheduler()
        call_id = jobcontext.new_call_id()
        attempts = max_attempts or self.max_attempts
        policy = self.retries if retries is True else (retries or None)
        save_call(call_id, workload, self.provider_name, attempts, policy, self._secret_names)
        try:
            if self.max_containers is not None and gate:
                async with self._lock():
                    await self._wait_for_room()
                    provider, handle = await scheduler.submit(workload, provider=self.provider_name, call_id=call_id)
            else:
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
            retries=policy,
        )

    @with_aio("spawn_async")
    def spawn(self, *args: P.args, **kwargs: P.kwargs) -> FunctionCall[R]:
        """Start a call and return at once; ``call.get()`` waits for its result."""
        return run_sync(self.spawn_async(*args, **kwargs))

    async def remote_async(self, *args: P.args, **kwargs: P.kwargs) -> R:
        call = await self.spawn_async(*args, **kwargs)
        try:
            return await call.get_async()
        except asyncio.CancelledError:
            await call.cancel_async()
            raise

    @with_aio("remote_async")
    def remote(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return run_sync(self.remote_async(*args, **kwargs))

    # Generators

    async def remote_gen_async(self, *args: P.args, **kwargs: P.kwargs) -> AsyncIterator[Any]:
        """Run a generator function remotely and yield its items as it produces them.

        Items travel through the home as they are made. A generator call is not retried or moved
        elsewhere when it fails, as items may already have been used.
        """
        from neocompute.engine.stream import stream_call

        if not self.is_generator:
            raise TypeError(f"{self.tag} is not a generator function: use remote()")
        call = await self._spawn(self._workload(args, kwargs, generator=True), max_attempts=1, retries=None)
        async for item in stream_call(call):
            yield item

    @with_aio("remote_gen_async")
    def remote_gen(self, *args: P.args, **kwargs: P.kwargs) -> Iterator[Any]:
        from neocompute.engine.stream import iterate_sync

        return iterate_sync(self.remote_gen_async(*args, **kwargs))

    # Many calls

    def _limit(self, max_concurrency: int | None) -> int:
        limit = max_concurrency
        if limit is None and self.pool is not None:
            limit = self.pool.capacity(self.max_containers)
        if limit is None and self.provider_name != AUTO:
            limit = get_provider(self.provider_name).capabilities().max_concurrency
        limit = limit or DEFAULT_MAP_CONCURRENCY
        if self.max_containers is not None and self.pool is None:
            limit = min(limit, self.max_containers)
        return limit

    async def _many(
        self,
        calls: Iterable[tuple[tuple[Any, ...], dict[str, Any]]],
        *,
        return_exceptions: bool,
        max_concurrency: int | None,
        order_outputs: bool = True,
    ) -> list[Any]:
        semaphore = asyncio.Semaphore(self._limit(max_concurrency))

        async def one(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            async with semaphore:
                return await self.remote_async(*args, **kwargs)

        tasks = [asyncio.ensure_future(one(a, k)) for a, k in calls]
        try:
            if order_outputs:
                return list(await asyncio.gather(*tasks, return_exceptions=return_exceptions))
            results: list[Any] = []
            for next_done in asyncio.as_completed(tasks):
                try:
                    results.append(await next_done)
                except Exception as exc:
                    if not return_exceptions:
                        raise
                    results.append(exc)
            return results
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def map_async(
        self,
        *iterables: Iterable[Any],
        kwargs: Mapping[str, Any] | None = None,
        order_outputs: bool = True,
        return_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> list[R | BaseException]:
        """Call the function once per item (several iterables are zipped), in parallel.

        Results come in input order, or as they finish with ``order_outputs=False``. On the first
        failure (unless ``return_exceptions``) the calls still running are cancelled and the error is raised.
        ``kwargs`` go to every call.
        """
        extra = dict(kwargs or {})
        return await self._many(
            ((args, extra) for args in zip(*iterables)),
            return_exceptions=return_exceptions,
            max_concurrency=max_concurrency,
            order_outputs=order_outputs,
        )

    @with_aio("map_async", iterable=True)
    def map(
        self,
        *iterables: Iterable[Any],
        kwargs: Mapping[str, Any] | None = None,
        order_outputs: bool = True,
        return_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> list[R | BaseException]:
        return run_sync(
            self.map_async(
                *iterables,
                kwargs=kwargs,
                order_outputs=order_outputs,
                return_exceptions=return_exceptions,
                max_concurrency=max_concurrency,
            )
        )

    async def starmap_async(
        self,
        input_iterator: Iterable[Sequence[Any]],
        *,
        kwargs: Mapping[str, Any] | None = None,
        order_outputs: bool = True,
        return_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> list[R | BaseException]:
        """Like ``map``, but each item is a tuple of arguments: ``add.starmap([(1, 2), (3, 4)])``."""
        extra = dict(kwargs or {})
        return await self._many(
            ((tuple(args), extra) for args in input_iterator),
            return_exceptions=return_exceptions,
            max_concurrency=max_concurrency,
            order_outputs=order_outputs,
        )

    @with_aio("starmap_async", iterable=True)
    def starmap(
        self,
        input_iterator: Iterable[Sequence[Any]],
        *,
        kwargs: Mapping[str, Any] | None = None,
        order_outputs: bool = True,
        return_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> list[R | BaseException]:
        return run_sync(
            self.starmap_async(
                input_iterator,
                kwargs=kwargs,
                order_outputs=order_outputs,
                return_exceptions=return_exceptions,
                max_concurrency=max_concurrency,
            )
        )

    async def for_each_async(
        self,
        *iterables: Iterable[Any],
        kwargs: Mapping[str, Any] | None = None,
        ignore_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> None:
        """Run the function on every item for its side effects; results are dropped."""
        await self.map_async(
            *iterables, kwargs=kwargs, return_exceptions=ignore_exceptions, max_concurrency=max_concurrency, order_outputs=False
        )

    @with_aio("for_each_async")
    def for_each(
        self,
        *iterables: Iterable[Any],
        kwargs: Mapping[str, Any] | None = None,
        ignore_exceptions: bool = False,
        max_concurrency: int | None = None,
    ) -> None:
        run_sync(self.for_each_async(*iterables, kwargs=kwargs, ignore_exceptions=ignore_exceptions, max_concurrency=max_concurrency))

    async def spawn_map_async(self, *iterables: Iterable[Any], kwargs: Mapping[str, Any] | None = None) -> list[FunctionCall[R]]:
        """Start one call per item and return their handles without waiting (``FunctionCall.gather`` waits)."""
        extra = dict(kwargs or {})
        return [await self.spawn_async(*args, **extra) for args in zip(*iterables)]

    @with_aio("spawn_map_async")
    def spawn_map(self, *iterables: Iterable[Any], kwargs: Mapping[str, Any] | None = None) -> list[FunctionCall[R]]:
        return run_sync(self.spawn_map_async(*iterables, kwargs=kwargs))

    # Warm pools (see neocompute.api.pool)

    def _pool(self) -> Any:
        from neocompute.api.pool import pool_for

        return pool_for(self)

    def keep_warm(self, containers: int) -> None:
        """Start containers now (and keep that many) so calls skip the cold start. Needs pool settings."""
        if self.pool is None:
            raise TypeError(f"{self.tag} has no warm pool: give it min_containers, scaledown_window, @nc.batched or @nc.concurrent")
        run_sync(self._pool().ensure_async(containers))

    def stop_containers(self) -> None:
        """Ask this function's warm containers to finish what they hold and stop."""
        if self.pool is not None:
            run_sync(self._pool().stop_async())

"""Warm containers: long-lived jobs that take many calls each.

A function becomes pooled with ``min_containers``, ``scaledown_window``,
``@nc.batched`` or ``@nc.concurrent``::

    @app.function(gpu="L4", scaledown_window=300)
    @nc.concurrent(max_inputs=8)
    def embed(text): ...

Its calls then go to warm containers instead of starting a job each. A container
starts when every running one is full (up to ``max_containers``), takes calls
through its inbox in the home, and stops after ``scaledown_window`` idle
seconds. ``min_containers`` (or ``f.keep_warm(n)``) keeps that many running
until their own time limit, even with nothing to do. Setup in a class's
``@nc.enter`` runs once per container.

With ``@nc.batched(max_batch_size=32, wait_ms=100)`` the function takes lists
(one per parameter) and returns a list; callers still pass single values.
``@nc.concurrent(max_inputs=8)`` lets one container run 8 calls at once (threads,
or one event loop per call for ``async def``).

The containers' state lives in the home (``pools/``), so another process, or
``Function.from_name`` on another machine, uses the same warm containers. What
there is no server for: scaling to zero is done by the containers themselves,
and starting new ones needs a client running (this process, a detached run or
``ncpt deploy``). A container lives at most ``PoolSettings.lifetime`` seconds
(default: the function's timeout, at least an hour). Calls a container holds
when it is lost are sent to another, so they may run twice.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import cloudpickle

from neocompute._aio import with_aio
from neocompute._sync import run_sync
from neocompute.api.secret import merge
from neocompute.config import get_config
from neocompute.core.workload import host_python_version, python_function_workload
from neocompute.engine.call import application_error
from neocompute.engine.jobcontext import home_storage
from neocompute.errors import JobCancelledError
from neocompute.runtime import pool as runtime
from neocompute.runtime import serialization

if TYPE_CHECKING:
    from neocompute.api.function import Function
    from neocompute.engine.call import FunctionCall

log = logging.getLogger("neocompute")

DEFAULT_MAX_CONTAINERS = 10
DEFAULT_SCALEDOWN = 60.0
MIN_LIFETIME = 3600


@dataclass(frozen=True)
class PoolSettings:
    min_containers: int = 0
    scaledown_window: float = DEFAULT_SCALEDOWN
    max_inputs: int = 1
    """Calls one container runs at once (``@nc.concurrent``)."""
    batch: tuple[int, float] | None = None
    """``(max_batch_size, wait_ms)`` (``@nc.batched``)."""
    lifetime: int | None = None
    """Longest a container runs, in seconds; ``None``: the function's timeout, at least an hour."""

    @classmethod
    def merge(cls, base: PoolSettings | None, **changes: Any) -> PoolSettings:
        given = {k: v for k, v in changes.items() if v is not None}
        if given.get("min_containers", 0) < 0 or given.get("max_inputs", 1) < 1:
            raise ValueError("min_containers must be >= 0 and max_inputs >= 1")
        return replace(base or cls(), **given)

    def capacity(self, max_containers: int | None) -> int:
        """Calls all containers can hold at once."""
        per = self.max_inputs * (self.batch[0] if self.batch else 1)
        return (max_containers or DEFAULT_MAX_CONTAINERS) * per


def batched(*, max_batch_size: int, wait_ms: float) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run calls in batches: the function takes a list per parameter and returns a list of results."""
    if max_batch_size < 1 or wait_ms < 0:
        raise ValueError("max_batch_size must be >= 1 and wait_ms >= 0")

    def mark(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.__neocompute_batched__ = (max_batch_size, float(wait_ms))  # type: ignore[attr-defined]
        return fn

    return mark


def concurrent(*, max_inputs: int, target_inputs: int | None = None) -> Callable[[Any], Any]:
    """Let one container run ``max_inputs`` calls at once (``target_inputs`` is accepted and ignored)."""
    if max_inputs < 1:
        raise ValueError("max_inputs must be >= 1")

    def mark(obj: Any) -> Any:
        obj.__neocompute_concurrent__ = max_inputs
        return obj

    return mark


def _source_digest(obj: Any) -> bytes:
    try:
        return inspect.getsource(obj).encode()
    except (OSError, TypeError):
        try:
            return cloudpickle.dumps(obj)
        except Exception:
            return repr(obj).encode()


def pool_key(function: Function[..., Any]) -> str:
    """Names the pool; changes when the code, image, resources or settings change."""
    source = getattr(function, "_pool_source", None)
    raw = source() if source is not None else _source_digest(function._fn)
    h = hashlib.sha256(raw)
    h.update(function._pool_identity().encode())
    h.update(function.image.spec.model_dump_json().encode())
    h.update(function.resources.model_dump_json().encode())
    h.update(json.dumps(sorted(function.volumes)).encode())
    h.update(repr(function.pool).encode())
    h.update(host_python_version().encode())
    safe = "".join(c if c.isalnum() or c in "._-" else "-" for c in function._pool_identity())[:80]
    return f"{safe}-{h.hexdigest()[:12]}"


@dataclass
class _Input:
    future: Future[Any]
    worker: str
    payload: bytes
    started: float


@dataclass
class _Own:
    call: FunctionCall[Any] | None
    keep: bool
    started: float


class Pool:
    def __init__(self, function: Function[..., Any], key: str) -> None:
        self.function = function
        self.settings: PoolSettings = function.pool or PoolSettings()
        self.storage = home_storage(get_config())
        self.key = key
        self.url = self.storage.url_for(f"pools/{key}")
        import fsspec

        self.fs, self.root = fsspec.core.url_to_fs(self.url, **self.storage.options)
        self.root = self.root.rstrip("/")
        self.max_containers = function.max_containers or DEFAULT_MAX_CONTAINERS
        self.lock = threading.RLock()
        self.inputs: dict[str, _Input] = {}
        self.own: dict[str, _Own] = {}
        self.dead: set[str] = set()
        self._thread: threading.Thread | None = None
        self._start_locks: dict[int, asyncio.Lock] = {}

    # Workers

    def _read_alive(self) -> dict[str, dict[str, Any]]:
        """Workers that look alive: a recent heartbeat and no ``gone`` marker."""
        found: dict[str, dict[str, Any]] = {}
        try:
            entries = self.fs.ls(f"{self.root}/workers", detail=False)
        except FileNotFoundError:
            entries = []
        now = time.time()
        for entry in entries:
            wid = entry.rstrip("/").rsplit("/", 1)[-1]
            if wid in self.dead:
                continue
            try:
                if self.fs.exists(f"{self.root}/workers/{wid}/gone"):
                    self.dead.add(wid)
                    continue
                info = json.loads(self.fs.cat_file(f"{self.root}/workers/{wid}/alive"))
            except (FileNotFoundError, ValueError):
                continue
            if now - float(info.get("t", 0)) < runtime.DEAD_AFTER and not info.get("stopping"):
                found[wid] = info
        return found

    def _live(self) -> dict[str, int]:
        """Worker id -> calls it can hold at once, including ours still starting."""
        per = self.settings.max_inputs * (self.settings.batch[0] if self.settings.batch else 1)
        live = {wid: int(info.get("max_inputs", 1)) * (self.settings.batch[0] if self.settings.batch else 1) for wid, info in self._read_alive().items()}
        with self.lock:
            for wid in self.own:
                if wid not in self.dead:
                    live.setdefault(wid, per)
        return live

    def _load(self) -> dict[str, int]:
        with self.lock:
            load: dict[str, int] = {}
            for item in self.inputs.values():
                load[item.worker] = load.get(item.worker, 0) + 1
            return load

    def _start_lock(self) -> asyncio.Lock:
        key = id(asyncio.get_running_loop())
        with self.lock:
            return self._start_locks.setdefault(key, asyncio.Lock())

    async def _start_worker(self, keep: bool = False) -> str:
        wid = f"w-{secrets.token_hex(6)}"
        fn = self.function
        settings = {"max_inputs": self.settings.max_inputs, "scaledown_window": self.settings.scaledown_window, "keep": keep}
        target, is_factory = fn._pool_target()
        lifetime = self.settings.lifetime or max(fn.resources.timeout, MIN_LIFETIME)
        await asyncio.to_thread(self._clear_stop)
        workload = python_function_workload(
            name=fn.tag,
            fn=runtime.serve,
            args=(self.url, self.storage.remote_options(), wid, settings, target, is_factory),
            kwargs={},
            resources=fn.resources.model_copy(update={"timeout": lifetime}),
            image=fn.image.spec,
            volumes=tuple(volume._mount(path) for path, volume in fn.volumes.items()),
            env=fn.env,
            secrets=merge(fn.secrets),
        )
        with self.lock:
            self.own[wid] = _Own(None, keep, time.monotonic())
        try:
            call = await fn._spawn(workload, max_attempts=1, retries=None, gate=False)
        except BaseException:
            with self.lock:
                self.own.pop(wid, None)
                self.dead.add(wid)
            raise
        with self.lock:
            self.own[wid].call = call
        log.info("Started warm container %s for %s as %s", wid, fn.tag, call.call_id)
        self._ensure_thread()
        return wid

    def _clear_stop(self) -> None:
        try:
            self.fs.rm(f"{self.root}/stop")
        except FileNotFoundError:
            pass

    async def _pick(self) -> str:
        async with self._start_lock():
            live, load = await asyncio.to_thread(self._live), self._load()
            free = [w for w, cap in live.items() if load.get(w, 0) < cap]
            if free:
                return min(free, key=lambda w: load.get(w, 0))
            if len(live) < self.max_containers:
                return await self._start_worker()
            return min(live, key=lambda w: load.get(w, 0))

    async def ensure_async(self, containers: int | None = None) -> None:
        """Have at least ``containers`` (default ``min_containers``) kept containers running."""
        want = self.settings.min_containers if containers is None else containers
        async with self._start_lock():
            alive = await asyncio.to_thread(self._read_alive)
            with self.lock:
                kept = {w for w, o in self.own.items() if o.keep and w not in self.dead}
            kept |= {w for w, info in alive.items() if info.get("keep")}
            for _ in range(max(0, want - len(kept))):
                await self._start_worker(keep=True)

    async def stop_async(self) -> None:
        """Every container finishes what it holds and stops."""
        await asyncio.to_thread(self.fs.pipe_file, f"{self.root}/stop", b"")

    # Calls

    async def spawn_async(self, args: tuple[Any, ...], kwargs: dict[str, Any], *, retry: int = 0) -> PoolCall:
        if self.settings.min_containers:
            await self.ensure_async()
        method, args, kwargs = self.function._pool_input(args, kwargs)
        payload = serialization.dumps((method, args, kwargs))
        input_id = f"in-{secrets.token_hex(8)}"
        wid = await self._pick()
        future: Future[Any] = Future()
        with self.lock:
            self.inputs[input_id] = _Input(future, wid, payload, time.monotonic())
        await asyncio.to_thread(self.fs.pipe_file, f"{self.root}/workers/{wid}/inbox/{input_id}.pkl", payload)
        self._ensure_thread()
        return PoolCall(self, input_id, future, (args, kwargs), retry)

    def cancel(self, input_id: str) -> None:
        try:
            self.fs.pipe_file(f"{self.root}/cancel/{input_id}", b"")
        except Exception as exc:
            log.debug("Could not mark %s cancelled: %s", input_id, exc)
        with self.lock:
            item = self.inputs.pop(input_id, None)
        if item is not None and not item.future.done():
            item.future.set_exception(JobCancelledError(f"Call {input_id} was cancelled", job_id=input_id))

    # The watcher

    def _ensure_thread(self) -> None:
        with self.lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._watch, name=f"neocompute-pool-{self.key[:20]}", daemon=True)
                self._thread.start()

    def _watch(self) -> None:
        last_check = 0.0
        while True:
            with self.lock:
                busy = bool(self.inputs) or any(w not in self.dead for w in self.own)
            if not busy:
                with self.lock:
                    self._thread = None
                return
            try:
                self._collect()
                if time.monotonic() - last_check >= 2.0:
                    last_check = time.monotonic()
                    self._check_workers()
            except Exception as exc:  # the home briefly unreachable, ...
                log.debug("Pool %s: %s", self.key, exc)
            time.sleep(max(0.05, min(get_config().poll_interval, 1.0)))

    def _collect(self) -> None:
        with self.lock:
            if not self.inputs:
                return
        try:
            names = self.fs.ls(f"{self.root}/outputs", detail=False)
        except FileNotFoundError:
            return
        for path in names:
            input_id = path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".pkl")
            with self.lock:
                item = self.inputs.get(input_id)
            if item is None:
                continue
            try:
                data = self.fs.cat_file(path)
                result = serialization.loads(data)
            except Exception:
                continue  # half written
            with self.lock:
                self.inputs.pop(input_id, None)
            try:
                self.fs.rm(path)
            except FileNotFoundError:
                pass
            if not item.future.done():
                item.future.set_result(result)

    def _check_workers(self) -> None:
        with self.lock:
            own = dict(self.own)
        for wid, record in own.items():
            if wid in self.dead or record.call is None:
                continue
            try:
                state = run_sync(record.call.status_async()).state
            except Exception:
                continue
            if state.is_terminal:
                self.dead.add(wid)
                try:
                    run_sync(record.call.get_async(timeout=5))
                except Exception as exc:
                    log.warning("Warm container %s of %s ended: %s", wid, self.function.tag, str(exc).splitlines()[0] if str(exc) else exc)
                if record.keep and self.settings.min_containers:
                    run_sync(self.ensure_async())
        alive = self._live()
        with self.lock:
            orphans = [(iid, item) for iid, item in self.inputs.items() if item.worker not in alive]
        for input_id, item in orphans:
            self._resend(input_id, item)

    def _resend(self, input_id: str, item: _Input) -> None:
        """Give a call whose container was lost to another (it may run twice)."""
        old = f"{self.root}/workers/{item.worker}/inbox/{input_id}.pkl"
        if self.fs.exists(f"{self.root}/outputs/{input_id}.pkl"):
            return
        wid = run_sync(self._pick())
        self.fs.pipe_file(f"{self.root}/workers/{wid}/inbox/{input_id}.pkl", item.payload)
        try:
            self.fs.rm(old)
        except FileNotFoundError:
            pass
        with self.lock:
            if input_id in self.inputs:
                self.inputs[input_id].worker = wid
        log.warning("Call %s of %s: its warm container %s was lost; sent to %s", input_id, self.function.tag, item.worker, wid)


class PoolCall:
    """A call given to a warm container. Like ``FunctionCall``, but it lives only in this process."""

    def __init__(self, pool: Pool, input_id: str, future: Future[Any], call: tuple[tuple[Any, ...], dict[str, Any]], retry: int) -> None:
        self._pool = pool
        self.call_id = self.job_id = self.object_id = input_id
        self._future = future
        self._call = call
        self._retry = retry
        self._next: PoolCall | None = None

    def __repr__(self) -> str:
        return f"PoolCall({self.call_id!r}, pool={self._pool.key!r})"

    async def get_async(self, timeout: float | None = None) -> Any:
        if self._next is not None:
            return await self._next.get_async(timeout)
        try:
            result = await asyncio.wait_for(asyncio.wrap_future(self._future), timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(f"Call {self.call_id} still running after {timeout}s") from None
        if result["ok"]:
            return result["value"]
        if result.get("stage") == "cancelled":
            raise JobCancelledError(f"Call {self.call_id} was cancelled", job_id=self.call_id)
        error = application_error(result, self.call_id)
        retries = self._pool.function.retries
        if retries is not None and self._retry < retries.max_retries and retries.should_retry(error):
            await asyncio.sleep(retries.delay(self._retry + 1))
            self._next = await self._pool.spawn_async(*self._call, retry=self._retry + 1)
            return await self._next.get_async(timeout)
        raise error

    @with_aio("get_async")
    def get(self, timeout: float | None = None) -> Any:
        return run_sync(self.get_async(timeout))

    async def cancel_async(self) -> None:
        await asyncio.to_thread(self._pool.cancel, self.call_id)

    @with_aio("cancel_async")
    def cancel(self, terminate_containers: bool = False) -> None:
        self._pool.cancel(self.call_id)


_pools: dict[str, Pool] = {}
_pools_lock = threading.Lock()


def pool_for(function: Function[..., Any]) -> Pool:
    cached = function.__dict__.get("_pool_key")
    key = cached if cached and cached[0] == id(function.pool) else None
    if key is None:
        key = (id(function.pool), pool_key(function))
        function.__dict__["_pool_key"] = key
    home = get_config().home or str(get_config().state_dir)
    with _pools_lock:
        pool = _pools.get(home + key[1])
        if pool is None:
            pool = _pools[home + key[1]] = Pool(function, key[1])
        return pool

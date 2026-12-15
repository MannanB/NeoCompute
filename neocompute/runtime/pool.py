"""A warm container: one long-lived job that takes many calls through the home.

Standard library, cloudpickle and fsspec only: this runs inside jobs.

Layout under a pool's directory in the home (``pools/<key>/``)::

    workers/<id>/alive          {"t": ..., "max_inputs": ..., "keep": ...}, rewritten every HEARTBEAT seconds
    workers/<id>/inbox/<in>.pkl a call given to this worker: cloudpickled (method, args, kwargs)
    workers/<id>/gone           written when the worker stops; what is left in its inbox goes elsewhere
    outputs/<in>.pkl            the result, in the worker's result format
    cancel/<in>                 skip this call if it hasn't started
    stop                        every worker finishes what it holds and stops

Each call goes to one worker's inbox, so no two workers take the same call;
an inbox entry is deleted only once its output is written. A worker that
dies with calls in its inbox leaves them for the client to send to another
(they may then run twice).

Setup (``@nc.enter`` methods of a class) runs once when the container starts,
which is the point of keeping it warm.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from neocompute.runtime import serialization

HEARTBEAT = 5.0
"""Seconds between heartbeats; a worker silent for 4 of these is taken for dead."""
DEAD_AFTER = 4 * HEARTBEAT
POLL = 0.25
STOP_CHECK = 2.0


def _failure(stage: str, exc: BaseException) -> dict[str, Any]:
    from neocompute.runtime.worker import _failure as failure

    return failure(stage, exc)


def _call(fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    value = fn(*args, **kwargs)
    if inspect.isawaitable(value):
        return asyncio.run(_await(value))
    return value


async def _await(value: Any) -> Any:
    return await value


class Handler:
    """What a worker runs: ``handle(method, args, kwargs)``. ``target`` is a function, or a factory that
    returns ``(dispatch, close)`` for a class instance (see ``neocompute.api.cls``)."""

    def __init__(self, target: Any, is_factory: bool) -> None:
        if is_factory:
            self.dispatch, self.close = target()
        else:
            self.dispatch = lambda method, args, kwargs: _call(target, args, kwargs)
            self.close = lambda: None
        self.resolve = getattr(self.dispatch, "resolve", None) or (lambda method: target)

    def batch_settings(self, method: str | None) -> tuple[int, float] | None:
        fn = self.resolve(method)
        return getattr(fn, "__neocompute_batched__", None)


def _bind_batch(fn: Callable[..., Any], calls: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> dict[str, list[Any]]:
    """Turn single calls into one call with a list per parameter."""
    signature = inspect.signature(fn)
    params = [p for p in signature.parameters.values() if p.name != "self"]
    columns: dict[str, list[Any]] = {p.name: [] for p in params}
    for args, kwargs in calls:
        bound = signature.bind(*((None,) if "self" in signature.parameters else ()), *args, **kwargs)
        for p in params:
            if p.name not in bound.arguments:
                raise TypeError(f"Batched call is missing argument {p.name!r}")
            columns[p.name].append(bound.arguments[p.name])
    return columns


class Worker:
    def __init__(self, fs: Any, root: str, worker_id: str, settings: dict[str, Any], handler: Handler) -> None:
        self.fs = fs
        self.root = root.rstrip("/")
        self.id = worker_id
        self.dir = f"{self.root}/workers/{worker_id}"
        self.max_inputs = int(settings.get("max_inputs") or 1)
        self.scaledown = float(settings.get("scaledown_window") or 60.0)
        self.keep = bool(settings.get("keep"))
        self.handler = handler
        self.busy: dict[str, Future[Any]] = {}
        self.done_count = 0
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=self.max_inputs, thread_name_prefix="neocompute-input")

    # Files

    def _inbox(self) -> list[str]:
        try:
            names = self.fs.ls(f"{self.dir}/inbox", detail=False)
        except FileNotFoundError:
            return []
        return sorted(n.rstrip("/").rsplit("/", 1)[-1] for n in names if n.endswith(".pkl"))

    def _exists(self, path: str) -> bool:
        try:
            return bool(self.fs.exists(path))
        except Exception:
            return False

    def heartbeat(self, stopping: bool = False) -> None:
        info = {"t": time.time(), "max_inputs": self.max_inputs, "keep": self.keep, "busy": len(self.busy), "stopping": stopping}
        self.fs.pipe_file(f"{self.dir}/alive", json.dumps(info).encode())

    def _finish(self, name: str, result: dict[str, Any]) -> None:
        input_id = name.removesuffix(".pkl")
        try:
            data = serialization.dumps(result)
        except BaseException as exc:
            data = serialization.dumps(_failure("serialize", exc))
        self.fs.pipe_file(f"{self.root}/outputs/{input_id}.pkl", data)
        try:
            self.fs.rm(f"{self.dir}/inbox/{name}")
        except FileNotFoundError:
            pass

    def _read(self, name: str) -> tuple[str | None, tuple[Any, ...], dict[str, Any]]:
        method, args, kwargs = serialization.loads(self.fs.cat_file(f"{self.dir}/inbox/{name}"))
        return method, tuple(args), dict(kwargs)

    # Work

    def _run_one(self, name: str) -> None:
        try:
            method, args, kwargs = self._read(name)
            value = self.handler.dispatch(method, args, kwargs)
            result = {"ok": True, "value": value}
        except BaseException as exc:
            result = _failure("execute", exc)
        self._finish(name, result)

    def _run_batch(self, method: str | None, names: list[str]) -> None:
        calls, good = [], []
        for name in names:
            try:
                _, args, kwargs = self._read(name)
                calls.append((args, kwargs))
                good.append(name)
            except BaseException as exc:
                self._finish(name, _failure("load", exc))
        if not good:
            return
        try:
            fn = self.handler.resolve(method)
            columns = _bind_batch(fn, calls)
            values = self.handler.dispatch(method, (), columns)
            values = list(values)
            if len(values) != len(good):
                raise ValueError(f"A batched function returned {len(values)} results for {len(good)} inputs")
            for name, value in zip(good, values):
                self._finish(name, {"ok": True, "value": value})
        except BaseException as exc:
            for name in good:
                self._finish(name, _failure("execute", exc))

    def _cancelled(self, name: str) -> bool:
        return self._exists(f"{self.root}/cancel/{name.removesuffix('.pkl')}")

    def _start(self, key: str, fn: Callable[..., None], *args: Any) -> None:
        future = self.executor.submit(fn, *args)
        with self.lock:
            self.busy[key] = future

        def finished(_: Future[Any]) -> None:
            with self.lock:
                self.busy.pop(key, None)
                self.done_count += 1

        future.add_done_callback(finished)

    def serve(self) -> dict[str, Any]:
        print(f"[neocompute] warm container {self.id} ready (max_inputs={self.max_inputs}, scaledown_window={self.scaledown:g}s)", flush=True)
        self.heartbeat()
        last_beat = last_stop_check = time.monotonic()
        idle_since = time.monotonic()
        waiting_since: dict[str, float] = {}
        stop = False
        while True:
            now = time.monotonic()
            if now - last_beat >= HEARTBEAT:
                self.heartbeat()
                last_beat = now
            if now - last_stop_check >= STOP_CHECK:
                stop = self._exists(f"{self.root}/stop")
                last_stop_check = now
            with self.lock:
                taken = set(self.busy) | {n for key in self.busy for n in key.split("|")}
            names = [n for n in self._inbox() if n not in taken]
            for name in list(names):
                if self._cancelled(name):
                    self._finish(name, {"ok": False, "stage": "cancelled", "exc_type": "neocompute.errors.JobCancelledError",
                                        "message": "cancelled", "traceback": "", "exception": None})
                    names.remove(name)
            free = self.max_inputs - len(self.busy)
            if names and free > 0:
                idle_since = now
                by_method: dict[str | None, list[str]] = {}
                for name in names:
                    try:
                        method = self._peek_method(name)
                    except Exception:
                        method = None
                    by_method.setdefault(method, []).append(name)
                for method, group in by_method.items():
                    batch = self.handler.batch_settings(method)
                    if batch is None:
                        for name in group[: max(0, self.max_inputs - len(self.busy))]:
                            self._start(name, self._run_one, name)
                        continue
                    size, wait_ms = int(batch[0]), float(batch[1])
                    for name in group:
                        waiting_since.setdefault(name, now)
                    oldest = min(waiting_since[n] for n in group)
                    if len(group) >= size or (now - oldest) * 1000 >= wait_ms or stop:
                        chosen = group[:size]
                        if len(self.busy) < self.max_inputs:
                            for name in chosen:
                                waiting_since.pop(name, None)
                            self._start("|".join(chosen), self._run_batch, method, chosen)
            if self.busy:
                idle_since = now
            elif not names:
                if stop or (not self.keep and now - idle_since >= self.scaledown):
                    break
            time.sleep(POLL)
        self.executor.shutdown(wait=True)
        try:
            self.handler.close()
        finally:
            self.fs.pipe_file(f"{self.dir}/gone", json.dumps({"t": time.time(), "done": self.done_count}).encode())
        print(f"[neocompute] warm container {self.id} stopping after {self.done_count} call(s)", flush=True)
        return {"worker": self.id, "calls": self.done_count}

    _methods: dict[str, str | None]

    def _peek_method(self, name: str) -> str | None:
        cache = self.__dict__.setdefault("_methods", {})
        if name not in cache:
            cache[name] = self._read(name)[0]
        return cache[name]


def serve(pool_url: str, options: dict[str, Any], worker_id: str, settings: dict[str, Any], target: Any, is_factory: bool) -> dict[str, Any]:
    """The function a warm container's job runs."""
    import fsspec

    fs, root = fsspec.core.url_to_fs(pool_url, **(options or {}))
    handler = Handler(target, is_factory)
    return Worker(fs, root, worker_id, settings, handler).serve()


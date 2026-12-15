"""``f.remote.aio(...)``: the async form of a blocking method, Modal style.

Every blocking method decorated with ``with_aio("name_async")`` keeps working as
before when called, and gains an ``.aio`` attribute that is its async
variant. The ``*_async`` methods stay too.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any


class _Bound:
    __slots__ = ("_sync", "aio")

    def __init__(self, sync: Callable[..., Any], aio: Callable[..., Any]) -> None:
        self._sync = sync
        self.aio = aio

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sync, name)

    def __repr__(self) -> str:
        return repr(self._sync)


class _AwaitableIter:
    """What ``f.map.aio(...)`` returns: await it for the list, or ``async for`` over the results."""

    def __init__(self, coro: Any) -> None:
        self._coro = coro

    def __await__(self) -> Any:
        return self._coro.__await__()

    def __aiter__(self) -> Any:
        async def items() -> Any:
            for item in await self._coro:
                yield item

        return items()


class _Method:
    def __init__(self, fn: Callable[..., Any], async_name: str, iterable: bool = False) -> None:
        self._fn = fn
        self._async_name = async_name
        self._iterable = iterable
        functools.update_wrapper(self, fn)

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        if obj is None:
            return self._fn
        aio = getattr(obj, self._async_name)
        if self._iterable:
            inner = aio
            aio = functools.wraps(inner)(lambda *a, **k: _AwaitableIter(inner(*a, **k)))
        return _Bound(self._fn.__get__(obj, owner), aio)


def with_aio(async_name: str, *, iterable: bool = False) -> Callable[[Callable[..., Any]], Any]:
    def decorate(fn: Callable[..., Any]) -> Any:
        return _Method(fn, async_name, iterable)

    return decorate


def with_aio_static(async_fn: Callable[..., Any]) -> Callable[[Callable[..., Any]], Any]:
    """For static methods: ``FunctionCall.gather.aio(...)``."""

    def decorate(fn: Callable[..., Any]) -> Any:
        bound = _Bound(fn, async_fn)
        return staticmethod(bound)  # type: ignore[arg-type]

    return decorate


class _Blocking:
    """A blocking method whose ``.aio`` runs it in a thread."""

    def __init__(self, fn: Callable[..., Any]) -> None:
        self._fn = fn
        functools.update_wrapper(self, fn)

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        if obj is None:
            return self._fn
        import asyncio

        bound = self._fn.__get__(obj, owner)

        async def aio(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(bound, *args, **kwargs)

        return _Bound(bound, aio)


def blocking(fn: Callable[..., Any]) -> Any:
    return _Blocking(fn)

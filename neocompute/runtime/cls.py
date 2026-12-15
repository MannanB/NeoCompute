"""Running methods of a user class inside a job. Standard library only.

The markers (``parameter``, ``enter``, ``exit``, ``method``) live here so a
class pickled by value can be unpickled where only the runtime is installed.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

_MISSING: Any = type("Missing", (), {"__repr__": lambda self: "MISSING"})()


class Parameter:
    """A class attribute set per instance: ``name: str = nc.parameter(default="small")``."""

    def __init__(self, default: Any = _MISSING, init: bool = True) -> None:
        self.default = default
        self.init = init
        self.name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"parameter(default={self.default!r})"

    @property
    def required(self) -> bool:
        return self.default is _MISSING


def parameter(*, default: Any = _MISSING, init: bool = True) -> Any:
    return Parameter(default, init)


def _marker(attr: str, value: Any = True) -> Callable[..., Any]:
    def factory(fn: Callable[..., Any] | None = None, /, **options: Any) -> Any:
        def mark(f: Callable[..., Any]) -> Callable[..., Any]:
            setattr(f, attr, options or value)
            return f

        return mark(fn) if fn is not None else mark

    return factory


enter = _marker("__neocompute_enter__")
"""Run once when a container starts, before any call: load the model here. ``@nc.enter()`` or ``@nc.enter``."""
exit = _marker("__neocompute_exit__")  # noqa: A001 - Modal's name
"""Run once when a container stops."""
method = _marker("__neocompute_method__")
"""A method that can be called remotely: ``Model().predict.remote(x)``."""


def parameters(user_cls: type) -> dict[str, Parameter]:
    found: dict[str, Parameter] = {}
    for klass in reversed(user_cls.__mro__):
        for name, value in vars(klass).items():
            if isinstance(value, Parameter):
                value.name = value.name or name
                found[name] = value
    return found


def _marked(user_cls: type, attr: str) -> list[str]:
    names: list[str] = []
    for klass in reversed(user_cls.__mro__):
        for name, value in vars(klass).items():
            if getattr(value, attr, None) and name not in names:
                names.append(name)
    return names


def methods(user_cls: type) -> list[str]:
    return _marked(user_cls, "__neocompute_method__")


def _run(value: Any) -> Any:
    if inspect.isawaitable(value):
        return asyncio.run(_await(value))
    return value


async def _await(value: Any) -> Any:
    return await value


def check_params(user_cls: type, given: dict[str, Any]) -> dict[str, Any]:
    params = parameters(user_cls)
    unknown = set(given) - set(params)
    if unknown:
        raise TypeError(f"{user_cls.__name__} has no parameter(s) {', '.join(sorted(unknown))}")
    missing = [n for n, p in params.items() if p.required and n not in given]
    if missing:
        raise TypeError(f"{user_cls.__name__} needs parameter(s) {', '.join(missing)}")
    return {n: given.get(n, p.default) for n, p in params.items()}


def instantiate(user_cls: type, params: dict[str, Any]) -> Any:
    """Make an instance with its parameters set, and run its ``@enter`` methods."""
    if parameters(user_cls):
        obj = user_cls.__new__(user_cls)
        for name, value in check_params(user_cls, params).items():
            object.__setattr__(obj, name, value)
    else:
        obj = user_cls()
    for name in _marked(user_cls, "__neocompute_enter__"):
        _run(getattr(obj, name)())
    return obj


def close(obj: Any) -> None:
    for name in _marked(type(obj), "__neocompute_exit__"):
        _run(getattr(obj, name)())


def run_method(user_cls: type, params: dict[str, Any], name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """One call in its own job: set up, call, clean up. A generator method cleans up when it is used up."""
    obj = instantiate(user_cls, params)
    bound = getattr(obj, name)
    if inspect.isgeneratorfunction(bound) or inspect.isasyncgenfunction(bound):
        return _closing_gen(obj, bound(*args, **kwargs))
    try:
        return _run(bound(*args, **kwargs))
    finally:
        close(obj)


def _closing_gen(obj: Any, gen: Any) -> Any:
    try:
        if inspect.isasyncgen(gen):
            loop = asyncio.new_event_loop()
            try:
                while True:
                    try:
                        yield loop.run_until_complete(gen.__anext__())
                    except StopAsyncIteration:
                        break
            finally:
                loop.close()
        else:
            yield from gen
    finally:
        close(obj)


class _Dispatch:
    def __init__(self, obj: Any) -> None:
        self.obj = obj

    def __call__(self, method_name: str | None, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        return _run(getattr(self.obj, method_name or "__call__")(*args, **kwargs))

    def resolve(self, method_name: str | None) -> Any:
        return getattr(self.obj, method_name or "__call__")


def factory(user_cls: type, params: dict[str, Any]) -> tuple[_Dispatch, Callable[[], None]]:
    """For a warm container: one instance, set up once, serving every call."""
    obj = instantiate(user_cls, params)
    return _Dispatch(obj), lambda: close(obj)

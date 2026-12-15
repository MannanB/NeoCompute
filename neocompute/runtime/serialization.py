"""Serialization of function calls and results with cloudpickle.

Functions from the user's own modules (anything not in the standard library,
site-packages or neocompute) are pickled by value, so the remote side does
not need the user's source tree to be importable. Imports those modules
make from other local modules are still resolved by name, so those
modules must be importable remotely (for example through a code mount).

By-value pickling of code objects needs the same Python minor version on
both sides.
"""

from __future__ import annotations

import functools
import site
import sys
import sysconfig
import threading
import types
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

import cloudpickle

PROTOCOL = 5
FORMAT_VERSION = 1

_registry_lock = threading.RLock()
_SKIP_TOP_LEVEL = {"neocompute", "cloudpickle"}


@lru_cache(maxsize=1)
def _system_paths() -> tuple[Path, ...]:
    paths: set[Path] = set()
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        value = sysconfig.get_paths().get(key)
        if value:
            paths.add(Path(value).resolve())
    try:
        paths.update(Path(p).resolve() for p in site.getsitepackages())
    except AttributeError:
        pass
    user_site = getattr(site, "getusersitepackages", lambda: None)()
    if user_site:
        paths.add(Path(user_site).resolve())
    return tuple(paths)


def is_user_module(module: types.ModuleType) -> bool:
    name = module.__name__
    if name == "__main__" or name.split(".")[0] in _SKIP_TOP_LEVEL:
        return False
    file = getattr(module, "__file__", None)
    if not file:
        return False
    path = Path(file).resolve()
    return not any(path.is_relative_to(root) for root in _system_paths())


def _user_modules(objects: Iterable[Any], depth: int = 3) -> set[types.ModuleType]:
    modules: set[types.ModuleType] = set()
    for obj in objects:
        if depth > 0:  # look inside containers and partials: a class handed over in a functools.partial, ...
            inner: list[Any] = []
            if isinstance(obj, functools.partial):
                inner = [obj.func, *obj.args, *obj.keywords.values()]
            elif isinstance(obj, (tuple, list, set, frozenset)):
                inner = list(obj)
            elif isinstance(obj, dict):
                inner = [*obj.keys(), *obj.values()]
            if inner:
                modules |= _user_modules(inner, depth - 1)
        if isinstance(obj, (types.FunctionType, type)):
            name = getattr(obj, "__module__", None)
        else:
            name = type(obj).__module__
        module = sys.modules.get(name) if name else None
        if module is not None and is_user_module(module):
            modules.add(module)
    return modules


@contextmanager
def _pickle_by_value(modules: set[types.ModuleType]) -> Iterator[None]:
    with _registry_lock:
        already = set(cloudpickle.list_registry_pickle_by_value())
        registered = [m for m in modules if m.__name__ not in already]
        for module in registered:
            cloudpickle.register_pickle_by_value(module)
        try:
            yield
        finally:
            for module in registered:
                cloudpickle.unregister_pickle_by_value(module)


def dumps_call(fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bytes:
    payload = {"version": FORMAT_VERSION, "fn": fn, "args": tuple(args), "kwargs": dict(kwargs)}
    with _pickle_by_value(_user_modules([fn, *args, *kwargs.values()])):
        return cloudpickle.dumps(payload, protocol=PROTOCOL)


def loads_call(data: bytes) -> tuple[Any, tuple[Any, ...], dict[str, Any]]:
    payload = cloudpickle.loads(data)
    if payload.get("version") != FORMAT_VERSION:
        raise ValueError(f"Unsupported payload version {payload.get('version')!r}")
    return payload["fn"], payload["args"], payload["kwargs"]


def dumps(obj: Any) -> bytes:
    return cloudpickle.dumps(obj, protocol=PROTOCOL)


def dumps_with_code(obj: Any, roots: Iterable[Any]) -> bytes:
    """Pickle ``obj``, with the user modules ``roots`` come from by value (for use on another machine)."""
    with _pickle_by_value(_user_modules(list(roots))):
        return cloudpickle.dumps(obj, protocol=PROTOCOL)


def loads(data: bytes) -> Any:
    return cloudpickle.loads(data)

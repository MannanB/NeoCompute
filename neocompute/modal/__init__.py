"""Modal's API on neocompute: ``import neocompute.modal as modal``.

Code written for Modal runs here with that one line changed, on whatever
providers neocompute picks (your machine, Kaggle, Modal itself, RunPod, ...).
Arguments mean what they mean in Modal: ``memory`` is in MiB, ``timeout``
defaults to 300 s, ``retries`` and ``max_containers`` work the same.

What differs, because there is no neocompute server:

* ``map``/``starmap`` return a list (iterating it works as before); ``.aio`` forms
  can be awaited or iterated with ``async for``.
* Named secrets come from this machine (``ncpt secret create``), not a dashboard.
* Web endpoints get a random public address per start (a Cloudflare quick tunnel)
  and run until cancelled or their timeout: no scaling to zero.
* Deployed functions are called by your own process (``Function.from_name`` reads the
  definition from your home); schedules need ``ncpt schedule`` running somewhere.

Anything with no equivalent raises an error that says so rather than being
silently ignored, except settings that only tune performance (``buffer_containers``,
``enable_memory_snapshot``, ``region``, ...), which are ignored with a warning.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from typing import Any

import neocompute as _nc
from neocompute.api.app import App as _App
from neocompute.api.cls import Cls
from neocompute.api.function import Function
from neocompute.api.image import Image as _Image
from neocompute.api.pool import batched, concurrent
from neocompute.api.retries import Retries
from neocompute.api.schedule import Cron, Period
from neocompute.api.secret import Secret
from neocompute.api.volume import Volume
from neocompute.core.resources import GPU
from neocompute.engine.call import FunctionCall
from neocompute.engine.output import enable_output
from neocompute.modal import exception
from neocompute.runtime.cls import enter, exit, method, parameter
from neocompute.runtime.context import current_function_call_id, current_input_id, is_local
from neocompute.runtime.kv import Dict, Queue
from neocompute.runtime.tunnel import Tunnel, forward

__all__ = [
    "App", "Cls", "Cron", "Dict", "Function", "FunctionCall", "Image", "Period", "Queue", "Retries", "Secret",
    "Tunnel", "Volume", "asgi_app", "batched", "concurrent", "current_function_call_id", "current_input_id",
    "enable_output", "enter", "exception", "exit", "fastapi_endpoint", "forward", "interact", "is_local", "method",
    "parameter", "web_endpoint", "web_server", "wsgi_app",
]  # fmt: skip

MODAL_DEFAULT_TIMEOUT = 300

_IGNORED = {
    "buffer_containers", "enable_memory_snapshot", "region", "cloud", "include_source", "serialized",
    "ephemeral_disk", "experimental_options", "restrict_modal_access", "checkpointing_enabled", "_experimental_scheduler_placement",
}  # fmt: skip
"""Performance or placement hints: no effect here."""
_REFUSED = {
    "network_file_systems": "network file systems (use a writable nc.Volume)",
    "proxy": "static-IP proxies",
    "i6pn": "private networking between containers",
    "block_network": "blocking the network (jobs here always have network access)",
    "cluster_size": "multi-node clusters",
    "rdma": "RDMA",
    "single_use_containers": "single-use containers (every call without a warm pool already gets its own job)",
    "mounts": "the old Mount API (use Image.add_local_dir / add_local_python_source)",
    "_experimental_buffer_containers": "buffer containers",
}
_RENAMED = {
    "concurrency_limit": "max_containers",
    "keep_warm": "min_containers",
    "container_idle_timeout": "scaledown_window",
}


def _gpu(value: Any) -> Any:
    """Modal GPU strings: ``"A100-80GB"``, ``"H100!"``, ``"any"``, ``"L4:2"``, or a list of them."""
    if isinstance(value, (list, tuple)):
        return [_gpu(v) for v in value]
    if not isinstance(value, str):
        return value
    name, _, count = value.partition(":")
    n = int(count) if count else 1
    name = name.strip().rstrip("!")
    if name.lower() == "any":
        return GPU(count=n)
    upper = name.upper()
    for size in ("40GB", "80GB"):
        if upper.endswith("-" + size):
            return GPU(type=upper[: -len(size) - 1], count=n, min_vram=float(size[:-2]))
    return GPU(type=name, count=n)


def _memory(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return tuple(v / 1024 if v is not None else None for v in value)
    return value / 1024


def translate(options: dict[str, Any], *, for_cls: bool = False) -> tuple[dict[str, Any], int | None]:
    """Modal function options -> neocompute ones, and ``max_inputs`` from ``allow_concurrent_inputs``."""
    options = dict(options)
    for old, new in _RENAMED.items():
        if old in options:
            value = options.pop(old)
            if value is not None:
                options.setdefault(new, value)
    refused = [f"{k} ({_REFUSED[k]})" for k in options if k in _REFUSED and options[k] not in (None, False, [], {}, ())]
    if refused:
        raise exception.InvalidError("neocompute does not support: " + "; ".join(refused))
    for key in [k for k in options if k in _IGNORED or k in _REFUSED]:
        if key in _IGNORED and options[key] not in (None, False, 0):
            warnings.warn(f"neocompute.modal ignores {key}=", stacklevel=4)
        options.pop(key)
    max_inputs = options.pop("allow_concurrent_inputs", None)
    if options.get("max_inputs") not in (None, 1):
        raise exception.InvalidError("max_inputs (containers that stop after N inputs) is not supported")
    options.pop("max_inputs", None)
    if "gpu" in options:
        options["gpu"] = _gpu(options["gpu"])
    if "memory" in options:
        options["memory"] = _memory(options["memory"])
    options.setdefault("timeout", MODAL_DEFAULT_TIMEOUT)
    if options.get("timeout") is None:
        options["timeout"] = MODAL_DEFAULT_TIMEOUT
    return options, max_inputs


class Image(_Image):
    """Modal's ``Image``. Builders with no equivalent here raise ``NotImplementedError``."""

    def _no(self, what: str) -> Any:
        raise NotImplementedError(f"Image.{what} is not supported by neocompute; use pip_install / apt_install / run_commands")

    def run_function(self, *args: Any, **kwargs: Any) -> Any:
        return self._no("run_function")

    def dockerfile_commands(self, *args: Any, **kwargs: Any) -> Any:
        return self._no("dockerfile_commands")

    @classmethod
    def from_dockerfile(cls, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("Image.from_dockerfile is not supported; build and push the image, then Image.from_registry")

    @classmethod
    def micromamba(cls, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("Conda images are not supported; use Image.debian_slim().pip_install(...)")

    def micromamba_install(self, *args: Any, **kwargs: Any) -> Any:
        return self._no("micromamba_install")

    def add_local_dir(self, local_path: Any, remote_path: str, *, copy: bool = False, ignore: Any = None) -> Image:  # type: ignore[override]
        if ignore is None or callable(ignore):
            return super().add_local_dir(local_path, remote_path)  # type: ignore[return-value]
        return super().add_local_dir(local_path, remote_path, ignore=ignore)  # type: ignore[return-value]


class App(_App):
    """Modal's ``App``: arguments as in Modal (``memory`` in MiB, ``timeout`` 300 s by default)."""

    def __init__(self, name: str | None = None, *, image: Any = None, secrets: Any = (), volumes: Any = None, include_source: Any = None, **kwargs: Any) -> None:
        if kwargs:
            raise exception.InvalidError(f"App() does not take: {', '.join(kwargs)}")
        super().__init__(name or "app", image=image, secrets=list(secrets), volumes=volumes)

    def function(self, fn: Callable[..., Any] | None = None, /, **options: Any) -> Any:  # type: ignore[override]
        options, max_inputs = translate(options)
        web = None
        name = options.pop("name", None)

        def decorate(f: Callable[..., Any]) -> Any:
            nonlocal web
            web = getattr(f, "__neocompute_web__", None)
            target = concurrent(max_inputs=max_inputs)(f) if max_inputs and max_inputs > 1 else f
            if web is not None:
                from neocompute.api.web import web_function

                return web_function(self, target, kind=web["kind"], port=web["port"], startup_timeout=web["startup_timeout"], options=options)
            return super(App, self).function(**options, **({"name": name} if name else {}))(target)

        return decorate(fn) if fn is not None else decorate

    def cls(self, _cls: type | None = None, /, **options: Any) -> Any:  # type: ignore[override]
        options, max_inputs = translate(options, for_cls=True)

        def decorate(user_cls: type) -> Any:
            if max_inputs and max_inputs > 1:
                concurrent(max_inputs=max_inputs)(user_cls)
            return super(App, self).cls(**options)(user_cls)

        return decorate(_cls) if _cls is not None else decorate


Stub = App


def _web(kind: str, port: int, startup_timeout: float) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def mark(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.__neocompute_web__ = {"kind": kind, "port": port, "startup_timeout": startup_timeout}  # type: ignore[attr-defined]
        return fn

    return mark


def asgi_app(*, label: str | None = None, custom_domains: Any = None, requires_proxy_auth: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Under ``@app.function()``: the function returns an ASGI app, served with uvicorn at a public address."""
    if custom_domains or requires_proxy_auth:
        raise exception.InvalidError("custom_domains and requires_proxy_auth are not supported")
    return _web("asgi", 8000, 300.0)


def web_server(port: int, *, startup_timeout: float = 5.0, label: str | None = None, custom_domains: Any = None, requires_proxy_auth: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Under ``@app.function()``: the function starts a server on ``port``."""
    if custom_domains or requires_proxy_auth:
        raise exception.InvalidError("custom_domains and requires_proxy_auth are not supported")
    return _web("server", port, max(startup_timeout, 5.0))


def _unsupported(name: str, hint: str) -> Callable[..., Any]:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(f"modal.{name} is not supported by neocompute; {hint}")

    return fail


wsgi_app = _unsupported("wsgi_app", "wrap the WSGI app for ASGI (e.g. a2wsgi) and use asgi_app")
fastapi_endpoint = _unsupported("fastapi_endpoint", "return a FastAPI app from an asgi_app function instead")
web_endpoint = _unsupported("web_endpoint", "return a FastAPI app from an asgi_app function instead")


def interact() -> None:
    """Modal opens a shell in the container here; neocompute has none, so this does nothing."""


def __getattr__(name: str) -> Any:
    value = getattr(_nc, name, None)
    if value is None:
        raise AttributeError(f"neocompute.modal has no {name!r} (Modal's {name} is not supported)")
    return value

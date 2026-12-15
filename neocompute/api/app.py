"""Apps group functions and classes and supply defaults for them."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from neocompute.api.function import Function
from neocompute.api.retries import Retries
from neocompute.core.resources import DEFAULT_TIMEOUT, GPU, ResourceSpec

if TYPE_CHECKING:
    from neocompute.api.cls import Cls
    from neocompute.api.image import Image
    from neocompute.api.schedule import Schedule
    from neocompute.api.secret import Secret
    from neocompute.api.volume import Volume

F = TypeVar("F", bound=Callable[..., Any])

_UNSET: Any = object()


def _pair(value: Any, what: str) -> tuple[float | None, float | None]:
    """``8`` or ``(request, limit)``."""
    if value is None:
        return None, None
    if isinstance(value, (tuple, list)):
        if len(value) != 2:
            raise ValueError(f"{what}= takes a number or a (request, limit) pair")
        request, limit = (float(v) if v is not None else None for v in value)
        if request is not None and limit is not None and limit < request:
            raise ValueError(f"{what} limit {limit:g} is below its request {request:g}")
        return request, limit
    return float(value), None


def resource_spec(
    *,
    gpu: Any = None,
    cpu: Any = None,
    memory: Any = None,
    timeout: int = DEFAULT_TIMEOUT,
    spot: bool | Literal["only"] | None = None,
    nonpreemptible: bool = False,
) -> ResourceSpec:
    if nonpreemptible:
        if spot not in (None, False):
            raise ValueError("nonpreemptible=True and spot= contradict each other")
        spot = False
    gpus = GPU.choices(gpu)
    cpu_request, cpu_limit = _pair(cpu, "cpu")
    memory_request, memory_limit = _pair(memory, "memory")
    return ResourceSpec(
        gpu=gpus[0] if gpus else None,
        gpu_fallbacks=gpus[1:],
        cpu=cpu_request,
        cpu_limit=cpu_limit,
        memory_gb=memory_request,
        memory_limit_gb=memory_limit,
        timeout=timeout,
        spot=spot,
    )


_RESOURCE_KEYS = ("gpu", "cpu", "memory", "timeout", "spot", "nonpreemptible")


def function_settings(original: Function[Any, Any] | None = None, **options: Any) -> dict[str, Any]:
    """Attribute values of a ``Function`` for ``App.function`` arguments; with ``original``, only those given change."""
    from neocompute.api.pool import PoolSettings

    unknown = set(options) - {
        *_RESOURCE_KEYS, "image", "volumes", "env", "secrets", "provider", "max_attempts", "retries",
        "max_containers", "min_containers", "scaledown_window", "schedule",
    }  # fmt: skip
    if unknown:
        raise TypeError(f"Unknown function option(s): {', '.join(sorted(unknown))}")
    settings: dict[str, Any] = {}
    if any(k in options for k in _RESOURCE_KEYS):
        base = original.resources if original is not None else ResourceSpec()
        current = {
            "gpu": [base.gpu, *base.gpu_fallbacks] if base.gpu else None,
            "cpu": (base.cpu, base.cpu_limit) if base.cpu_limit else base.cpu,
            "memory": (base.memory_gb, base.memory_limit_gb) if base.memory_limit_gb else base.memory_gb,
            "timeout": base.timeout,
            "spot": base.spot,
        }
        given = {k: options[k] for k in _RESOURCE_KEYS if k in options}
        if given.get("nonpreemptible") and "spot" not in given:
            current["spot"] = None
        settings["resources"] = resource_spec(**{**current, **given})
    if "image" in options and options["image"] is not None:
        settings["image"] = options["image"]
    if "volumes" in options:
        settings["volumes"] = dict(options["volumes"] or {})
    if "env" in options:
        settings["env"] = {k: str(v) for k, v in (options["env"] or {}).items()}
    if "secrets" in options:
        settings["secrets"] = list(options["secrets"] or [])
    if "provider" in options:
        settings["_provider"] = options["provider"]
    if "max_attempts" in options:
        settings["_max_attempts"] = options["max_attempts"]
    if "retries" in options:
        settings["retries"] = Retries.coerce(options["retries"])
    if "max_containers" in options:
        settings["max_containers"] = options["max_containers"]
    if "schedule" in options:
        settings["schedule"] = options["schedule"]
    if "min_containers" in options or "scaledown_window" in options:
        pool = original.pool if original is not None else None
        settings["pool"] = PoolSettings.merge(
            pool, min_containers=options.get("min_containers"), scaledown_window=options.get("scaledown_window")
        )
    return settings


class App:
    """A group of functions and classes, with defaults for them: ``app = nc.App("demo", image=...)``."""

    def __init__(
        self,
        name: str,
        *,
        image: Image | None = None,
        provider: str | None = None,
        secrets: Sequence[Secret] = (),
        volumes: Mapping[str, Volume] | None = None,
    ) -> None:
        self.name = name
        self.image = image
        self.provider = provider
        self.secrets = list(secrets)
        self.volumes = dict(volumes or {})
        self.functions: dict[str, Function[..., Any]] = {}
        self.classes: dict[str, Cls] = {}
        self.local_entrypoints: dict[str, Callable[..., Any]] = {}

    def __repr__(self) -> str:
        return f"App({self.name!r})"

    @property
    def registered_functions(self) -> dict[str, Function[..., Any]]:
        return dict(self.functions)

    def function(
        self,
        fn: Callable[..., Any] | None = None,
        /,
        *,
        image: Image | None = None,
        gpu: GPU | int | str | bool | Sequence[GPU | str] | None = None,
        cpu: float | tuple[float, float] | None = None,
        memory: float | tuple[float, float] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        spot: bool | Literal["only"] | None = None,
        nonpreemptible: bool = False,
        volumes: Mapping[str, Volume] | None = None,
        env: Mapping[str, str] | None = None,
        secrets: Sequence[Secret] = (),
        provider: str | None = None,
        max_attempts: int | None = None,
        retries: int | Retries | None = None,
        max_containers: int | None = None,
        min_containers: int | None = None,
        scaledown_window: float | None = None,
        schedule: Schedule | None = None,
        name: str | None = None,
    ) -> Any:
        """Register a function. ``memory`` is in GB; ``timeout`` is in seconds.

        ``gpu`` takes ``"T4"``, ``"A100:2"``, ``nc.GPU(min_vram=24)`` or a list in order of preference.
        ``cpu`` and ``memory`` take a number or a ``(request, limit)`` pair: placement uses the request,
        providers that enforce limits get the limit.

        ``spot=True`` lets it run on cheaper spot machines, which can be taken back at any time: the call
        then resumes elsewhere from its last checkpoint, falling back to on-demand machines. ``"only"``
        never pays for on-demand. ``nonpreemptible=True`` is ``spot=False``. Default: ``Config.spot``.

        ``retries`` runs a call again when the function raises or times out (``nc.Retries`` sets the backoff).
        ``max_attempts`` overrides ``Config.max_attempts`` (moving a call after an infrastructure failure).

        ``max_containers`` caps how many of its calls run at once. ``min_containers`` and ``scaledown_window``
        (seconds idle before a container stops) make it a warm pool: long-lived containers that take
        many calls each (see ``neocompute.api.pool``).

        ``secrets`` come on top of the app's; ``volumes`` are added to the app's.
        """
        settings = function_settings(
            gpu=gpu, cpu=cpu, memory=memory, timeout=timeout, spot=spot, nonpreemptible=nonpreemptible,
            retries=retries, max_containers=max_containers, schedule=schedule,
            **({"min_containers": min_containers, "scaledown_window": scaledown_window}
               if min_containers is not None or scaledown_window is not None else {}),
        )  # fmt: skip

        def decorate(f: Callable[..., Any]) -> Function[..., Any]:
            if isinstance(f, Function):
                raise TypeError("This function is already registered; apply @app.function once")
            pool = _pool_from_markers(f, settings.get("pool"))
            function = Function(
                f,
                app=self,
                image=image or self.image,
                resources=settings["resources"],
                volumes={**self.volumes, **(volumes or {})},
                env=env,
                secrets=[*self.secrets, *secrets],
                provider=provider,
                max_attempts=max_attempts,
                retries=settings["retries"],
                max_containers=max_containers,
                pool=pool,
                name=name,
            )
            function.schedule = schedule
            self.functions[function._name] = function
            return function

        return decorate(fn) if fn is not None else decorate

    def cls(self, _cls: type | None = None, /, **options: Any) -> Any:
        """Register a class whose methods run remotely, with setup that runs once per container.

        Takes ``App.function``'s arguments. See ``neocompute.api.cls``.
        """
        from neocompute.api.cls import Cls

        def decorate(user_cls: type) -> Cls:
            if not isinstance(user_cls, type):
                raise TypeError("@app.cls decorates a class")
            cls = Cls(user_cls, self, options)
            self.classes[user_cls.__name__] = cls
            return cls

        return decorate(_cls) if _cls is not None else decorate

    def local_entrypoint(self, fn: Callable[..., Any] | None = None, /, *, name: str | None = None) -> Any:
        """Mark the function ``ncpt run file.py`` calls, with arguments taken from the command line."""

        def decorate(f: Callable[..., Any]) -> Callable[..., Any]:
            key = name or f.__name__
            calls = {"count": 0}

            def entrypoint(*args: Any, **kwargs: Any) -> Any:
                calls["count"] += 1
                return f(*args, **kwargs)

            entrypoint.__wrapped__ = f  # type: ignore[attr-defined]
            entrypoint.__name__ = f.__name__
            entrypoint.__doc__ = f.__doc__
            entrypoint.__neocompute_calls__ = calls  # type: ignore[attr-defined]
            self.local_entrypoints[key] = entrypoint
            return entrypoint

        return decorate(fn) if fn is not None else decorate

    def web_server(self, port: int, *, startup_timeout: float = 300.0, **options: Any) -> Callable[[Callable[..., Any]], Function[..., Any]]:
        """A function that starts a web server on ``port`` (and returns). See ``neocompute.api.web``."""
        from neocompute.api.web import web_function

        return lambda f: web_function(self, f, kind="server", port=port, startup_timeout=startup_timeout, options=options)

    def asgi_app(self, *, port: int = 8000, startup_timeout: float = 300.0, **options: Any) -> Callable[[Callable[..., Any]], Function[..., Any]]:
        """A function returning an ASGI app (FastAPI, Starlette, ...), served with uvicorn. See ``neocompute.api.web``."""
        from neocompute.api.web import web_function

        return lambda f: web_function(self, f, kind="asgi", port=port, startup_timeout=startup_timeout, options=options)

    @contextlib.contextmanager
    def run(self, *, show_output: bool = True) -> Iterator[App]:
        """For Modal-style scripts: ``with app.run(): f.remote()``. Shows remote output while inside."""
        from neocompute.engine.output import enable_output

        if show_output:
            with enable_output():
                yield self
        else:
            yield self

    def deploy(self, *, name: str | None = None) -> list[str]:
        """Publish this app's functions and classes to the home, for ``Function.from_name``. See ``neocompute.api.deploy``."""
        from neocompute.api.deploy import deploy_app

        return deploy_app(self, name=name)


def _pool_from_markers(fn: Callable[..., Any], pool: Any) -> Any:
    """Fold ``@nc.batched`` / ``@nc.concurrent`` markers on ``fn`` into its pool settings."""
    from neocompute.api.pool import PoolSettings

    batched = getattr(fn, "__neocompute_batched__", None)
    concurrent = getattr(fn, "__neocompute_concurrent__", None)
    if batched is None and concurrent is None:
        return pool
    return PoolSettings.merge(pool, batch=batched, max_inputs=concurrent)

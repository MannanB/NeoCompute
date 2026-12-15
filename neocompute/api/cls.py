"""Classes whose methods run remotely, with setup that runs once::

    @app.cls(gpu="L4", scaledown_window=300)
    class Model:
        name: str = nc.parameter(default="Qwen/Qwen2.5-0.5B")

        @nc.enter()
        def load(self):
            self.pipe = load_pipeline(self.name)

        @nc.method()
        def generate(self, prompt):
            return self.pipe(prompt)

    Model(name="...").generate.remote("Hi")

Without pool settings each call is its own job, so ``@nc.enter`` runs for
each call. With them (``min_containers``, ``scaledown_window``,
``@nc.concurrent``, ``@nc.batched`` on a method) calls go to warm containers
that ran ``@nc.enter`` once (see ``neocompute.api.pool``). ``@nc.exit``
runs when the instance is done: after the call, or when a container stops.

Instances with different parameters never share containers.
"""

from __future__ import annotations

import functools
import inspect
from typing import TYPE_CHECKING, Any

from neocompute.api.function import Function
from neocompute.runtime import cls as rcls

if TYPE_CHECKING:
    from neocompute.api.app import App


def _pool_markers(user_cls: type) -> dict[str, Any]:
    markers: dict[str, Any] = {}
    concurrent = getattr(user_cls, "__neocompute_concurrent__", None)
    if concurrent is not None:
        markers["max_inputs"] = concurrent
    for name in rcls.methods(user_cls):
        fn = getattr(user_cls, name)
        batched = getattr(fn, "__neocompute_batched__", None)
        if batched is not None:
            markers["batch"] = batched
        if getattr(fn, "__neocompute_concurrent__", None) is not None:
            markers["max_inputs"] = fn.__neocompute_concurrent__
    return markers


class Cls:
    """A registered class. Call it with its parameters to get an instance whose methods run remotely."""

    def __init__(self, user_cls: type, app: App | None, options: dict[str, Any]) -> None:
        from neocompute.api.app import function_settings
        from neocompute.api.pool import PoolSettings

        self._user_cls = user_cls
        self.app = app
        self._options = dict(options)
        self.name = options.pop("name", None) or user_cls.__name__
        image = options.pop("image", None) or (app.image if app else None)
        volumes = {**(app.volumes if app else {}), **(options.pop("volumes", None) or {})}
        secrets = [*(app.secrets if app else []), *(options.pop("secrets", None) or [])]
        env = options.pop("env", None)
        provider = options.pop("provider", None)
        max_attempts = options.pop("max_attempts", None)
        settings = function_settings(**options)
        pool = settings.get("pool")
        markers = _pool_markers(user_cls)
        if markers:
            pool = PoolSettings.merge(pool, **markers)
        self._template = Function(
            _placeholder,
            app=app,
            image=image,
            resources=settings.get("resources"),
            volumes=volumes,
            env=env,
            secrets=secrets,
            provider=provider,
            max_attempts=max_attempts,
            retries=settings.get("retries"),
            max_containers=settings.get("max_containers"),
            pool=pool,
            name=self.name,
        )
        self._methods = rcls.methods(user_cls)
        functools.update_wrapper(self, user_cls, updated=())

    def __repr__(self) -> str:
        return f"Cls({self.tag!r})"

    @classmethod
    def from_name(cls, app_name: str, name: str, *, environment_name: str | None = None) -> Cls:
        """A class of an app deployed to your home (``ncpt deploy``)."""
        from neocompute.api.deploy import cls_from_name

        return cls_from_name(app_name, name)

    lookup = from_name

    def hydrate(self) -> Cls:
        return self

    @property
    def tag(self) -> str:
        return self._template.tag

    @property
    def parameters(self) -> dict[str, Any]:
        return {n: p.default for n, p in rcls.parameters(self._user_cls).items()}

    def __call__(self, *args: Any, **params: Any) -> Obj:
        if args:
            raise TypeError(f"{self.name} takes its parameters by name")
        return Obj(self, rcls.check_params(self._user_cls, params))

    def with_options(self, **options: Any) -> Cls:
        """A copy with other settings (``App.function``'s arguments): ``Model.with_options(gpu="A100")()``."""
        copy = Cls.__new__(Cls)
        copy.__dict__.update(self.__dict__)
        copy._template = self._template.with_options(**options)
        return copy

    def __getattr__(self, name: str) -> Any:
        # ``Model.generate.remote(...)`` for a class without required parameters
        if name.startswith("_") or name not in self.__dict__.get("_methods", ()):
            raise AttributeError(name)
        try:
            instance = self()
        except TypeError as exc:  # required parameters: there is no instance to take it from
            raise AttributeError(f"{self.name}.{name}: {exc}") from None
        return getattr(instance, name)


class Obj:
    """An instance of a registered class: its methods are ``Function``s (``.remote``, ``.map``, ``.spawn``, ...)."""

    def __init__(self, cls: Cls, params: dict[str, Any]) -> None:
        self._cls = cls
        self._params = params
        self._bound: dict[str, MethodFunction] = {}
        self._local: Any = None

    def __repr__(self) -> str:
        args = ", ".join(f"{k}={v!r}" for k, v in self._params.items())
        return f"{self._cls.name}({args})"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._cls._methods:
            raise AttributeError(f"{self._cls.name}.{name} is not a @nc.method()")
        if name not in self._bound:
            self._bound[name] = MethodFunction(self, name)
        return self._bound[name]

    def _local_instance(self) -> Any:
        if self._local is None:
            self._local = rcls.instantiate(self._cls._user_cls, self._params)
        return self._local


class MethodFunction(Function[..., Any]):
    """One method of one instance."""

    def __init__(self, obj: Obj, method: str) -> None:
        self.__setstate__(obj._cls._template.__getstate__())
        self._obj = obj
        self._method = method
        raw = getattr(obj._cls._user_cls, method)
        self._fn = raw
        self._name = f"{obj._cls.name}.{method}"
        functools.update_wrapper(self, raw)

    def __repr__(self) -> str:
        return f"Function({self.tag!r})"

    @property
    def is_generator(self) -> bool:
        return inspect.isgeneratorfunction(self._fn) or inspect.isasyncgenfunction(self._fn)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.local(*args, **kwargs)

    def local(self, *args: Any, **kwargs: Any) -> Any:
        """Run here, on an instance set up here (once per ``Obj``)."""
        return getattr(self._obj._local_instance(), self._method)(*args, **kwargs)

    def get_raw_f(self) -> Any:
        return self._fn

    def _target(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, tuple[Any, ...], dict[str, Any]]:
        return rcls.run_method, (self._obj._cls._user_cls, self._obj._params, self._method, args, kwargs), {}

    def _pool_target(self) -> tuple[Any, bool]:
        target = functools.partial(rcls.factory, self._obj._cls._user_cls, self._obj._params)
        return target, True

    def _pool_input(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[str | None, tuple[Any, ...], dict[str, Any]]:
        return self._method, args, kwargs

    def _pool_source(self) -> bytes:
        try:
            return inspect.getsource(self._obj._cls._user_cls).encode()
        except (OSError, TypeError):
            return repr(self._obj._cls._user_cls).encode()

    def _pool_identity(self) -> str:
        params = ",".join(f"{k}={v!r}" for k, v in sorted(self._obj._params.items()))
        return f"{self._obj._cls.tag}({params})"




def _placeholder(*args: Any, **kwargs: Any) -> Any:  # the template Function's callable; never run
    raise TypeError("Call a method of an instance: Model().method.remote(...)")

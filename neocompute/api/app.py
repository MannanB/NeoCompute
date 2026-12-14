"""Apps group functions and supply defaults for them."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload

from neocompute.api.function import Function
from neocompute.core.resources import DEFAULT_TIMEOUT, GPU, ResourceSpec

if TYPE_CHECKING:
    from neocompute.api.image import Image
    from neocompute.api.volume import Volume

F = TypeVar("F", bound=Callable[..., Any])


class App:
    def __init__(self, name: str, *, image: Image | None = None, provider: str | None = None) -> None:
        self.name = name
        self.image = image
        self.provider = provider
        self.functions: dict[str, Function[..., Any]] = {}

    def __repr__(self) -> str:
        return f"App({self.name!r})"

    @overload
    def function(self, fn: F, /) -> Function[..., Any]: ...

    @overload
    def function(
        self,
        *,
        image: Image | None = None,
        gpu: GPU | int | str | bool | None = None,
        cpu: float | None = None,
        memory: float | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        spot: bool | Literal["only"] | None = None,
        volumes: Mapping[str, Volume] | None = None,
        env: Mapping[str, str] | None = None,
        provider: str | None = None,
        max_attempts: int | None = None,
    ) -> Callable[[F], Function[..., Any]]: ...

    def function(
        self,
        fn: Callable[..., Any] | None = None,
        /,
        *,
        image: Image | None = None,
        gpu: GPU | int | str | bool | None = None,
        cpu: float | None = None,
        memory: float | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        spot: bool | Literal["only"] | None = None,
        volumes: Mapping[str, Volume] | None = None,
        env: Mapping[str, str] | None = None,
        provider: str | None = None,
        max_attempts: int | None = None,
    ) -> Any:
        """Register a function. ``memory`` is in GB; ``timeout`` is in seconds.

        ``spot=True`` lets it run on cheaper spot machines, which can be taken back at any time: the call
        then resumes elsewhere from its last checkpoint, falling back to on-demand machines. ``"only"``
        never pays for on-demand. Default: ``Config.spot``.

        ``max_attempts`` overrides ``Config.max_attempts`` (failover after infrastructure failures)."""
        resources = ResourceSpec(gpu=GPU.coerce(gpu), cpu=cpu, memory_gb=memory, timeout=timeout, spot=spot)

        def decorate(f: Callable[..., Any]) -> Function[..., Any]:
            function = Function(
                f,
                app=self,
                image=image or self.image,
                resources=resources,
                volumes=volumes,
                env=env,
                provider=provider,
                max_attempts=max_attempts,
            )
            self.functions[f.__qualname__] = function
            return function

        return decorate(fn) if fn is not None else decorate

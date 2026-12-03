"""Provider registry.

Providers are registered by name, either as a class or as a lazy
``"module:Class"`` path so optional dependencies load only when used.
"""

from __future__ import annotations

import importlib
import json
import threading
from typing import TYPE_CHECKING

from neocompute.config import Config, get_config
from neocompute.errors import ConfigError

if TYPE_CHECKING:
    from neocompute.providers.base import Provider

_registry: dict[str, type[Provider] | str] = {
    "local": "neocompute.providers.local:LocalProvider",
}
_instances: dict[tuple[str, str, str], Provider] = {}
_lock = threading.Lock()


def register_provider(name: str, provider: type[Provider] | str) -> None:
    with _lock:
        _registry[name] = provider
        for key in [k for k in _instances if k[0] == name]:
            del _instances[key]


def available_providers() -> list[str]:
    return sorted(_registry)


def _resolve(name: str) -> type[Provider]:
    entry = _registry.get(name)
    if entry is None:
        raise ConfigError(f"Unknown provider {name!r}. Available: {', '.join(available_providers())}")
    if isinstance(entry, str):
        module, _, attr = entry.partition(":")
        entry = getattr(importlib.import_module(module), attr)
        _registry[name] = entry
    return entry


def get_provider(name: str | None = None, config: Config | None = None) -> Provider:
    """Return the shared provider instance for ``name`` under ``config``."""
    config = config or get_config()
    name = name or config.provider
    options = config.providers.get(name, {})
    key = (name, str(config.state_dir), json.dumps(options, sort_keys=True, default=str))
    with _lock:
        instance = _instances.get(key)
        if instance is None:
            instance = _resolve(name).from_config(dict(options), config)
            _instances[key] = instance
        return instance

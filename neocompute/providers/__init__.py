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

AUTO = "auto"

_registry: dict[str, type[Provider] | str] = {
    "local": "neocompute.providers.local:LocalProvider",
    "ssh": "neocompute.providers.ssh:SshProvider",
    "modal": "neocompute.providers.modal:ModalProvider",
    "huggingface": "neocompute.providers.huggingface:HuggingFaceProvider",
    "lightning": "neocompute.providers.lightning:LightningProvider",
    "thunder": "neocompute.providers.thunder:ThunderProvider",
    "runpod": "neocompute.providers.runpod:RunPodProvider",
    "vast": "neocompute.providers.vast:VastProvider",
    "gcp": "neocompute.providers.gcp:GcpProvider",
    "kaggle": "neocompute.providers.kaggle:KaggleProvider",
    "colab": "neocompute.providers.colab:ColabProvider",
}
_instances: dict[tuple[str, str, str], Provider] = {}
_lock = threading.Lock()


def register_provider(name: str, provider: type[Provider] | str) -> None:
    with _lock:
        _registry[name] = provider
        for key in [k for k in _instances if k[0] == name]:
            del _instances[key]


def available_providers() -> list[str]:
    """Registered provider names, in default preference order for ``"auto"``."""
    return list(_registry)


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
    if name == AUTO:
        raise ConfigError("'auto' is a scheduling mode, not a provider; use Scheduler.plan()")
    options = config.providers.get(name, {})
    key = (name, str(config.state_dir), json.dumps([options, config.home, config.storage_options], sort_keys=True, default=str))
    with _lock:
        instance = _instances.get(key)
        if instance is None:
            instance = _resolve(name).from_config(dict(options), config)
            _instances[key] = instance
        return instance


def provider_availability(name: str, config: Config | None = None) -> str | None:
    """``None`` if ``name`` can be used here, else the reason it cannot."""
    config = config or get_config()
    try:
        cls = _resolve(name)
    except ImportError as exc:
        return f"not installed ({exc.name or exc})"
    except ConfigError as exc:  # an old config may name a provider that no longer exists
        return str(exc)
    return cls.availability(config.providers.get(name, {}))


def auto_provider_names(config: Config | None = None) -> list[str]:
    """Providers ``"auto"`` picks from: ``auto_providers`` if set, else every one."""
    config = config or get_config()
    return list(config.auto_providers) if config.auto_providers is not None else available_providers()

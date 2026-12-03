"""Global configuration.

Values come from defaults, then ``NEOCOMPUTE_*`` environment variables, then
``configure(...)`` calls::

    neocompute.configure(provider="local", free_only=True)
    neocompute.configure(providers={"local": {"mode": "docker"}})

Each ``configure`` call replaces the global ``Config`` object. Code that
captured the old object keeps a consistent view.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _default_state_dir() -> Path:
    return Path(os.environ.get("NEOCOMPUTE_STATE_DIR", "~/.neocompute")).expanduser()


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = Field(default_factory=lambda: os.environ.get("NEOCOMPUTE_PROVIDER", "local"))
    """Default provider for functions and apps that do not name one."""

    free_only: bool = Field(default_factory=lambda: _env_bool("NEOCOMPUTE_FREE_ONLY", True))
    """Only use offers that are known to cost nothing. Offers with unknown cost are rejected."""

    state_dir: Path = Field(default_factory=_default_state_dir)
    """Directory for the SQLite job store and local provider data."""

    providers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """Provider-specific options, keyed by provider name."""

    poll_interval: float = Field(default=1.0, gt=0)
    """Longest delay, in seconds, between job status polls."""

    @field_validator("state_dir")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return Path(value).expanduser().absolute()


_lock = threading.Lock()
_config: Config | None = None


def get_config() -> Config:
    global _config
    with _lock:
        if _config is None:
            _config = Config()
        return _config


def configure(**options: Any) -> Config:
    """Update global configuration. Unknown keys raise a validation error."""
    global _config
    current = get_config()
    with _lock:
        _config = Config.model_validate({**current.model_dump(), **options})
        return _config


def reset_config() -> None:
    """Discard configuration set with ``configure``; mostly useful in tests."""
    global _config
    with _lock:
        _config = None

"""Global configuration.

Values come from defaults, then the config file, then ``NEOCOMPUTE_*``
environment variables (``PROVIDER``, ``FREE_ONLY``, ``STATE_DIR``,
``HOME``, ``SPOT``), then ``configure(...)`` calls::

    neocompute.configure(provider="local", free_only=True)
    neocompute.configure(providers={"local": {"mode": "docker"}})

Each ``configure`` call replaces the global ``Config`` object. Code that
captured the old object keeps a consistent view.

The config file is TOML, at ``$NEOCOMPUTE_CONFIG`` or
``~/.neocompute/config.toml``, with the same keys as ``Config``::

    provider = "auto"
    free_only = true
    home = "s3://my-bucket/neocompute"

    [providers.modal]
    monthly_credits_usd = 30

It matters most for the command line and the dashboard, which run in their
own process and never see ``configure`` calls made in your code.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ENV_CONFIG = "NEOCOMPUTE_CONFIG"
ENV_CLIENT_CONFIG = "NEOCOMPUTE_CLIENT_CONFIG"
"""Set by the local provider for its jobs: the submitting process's configuration, as JSON, so a
function that calls other functions submits them the way its caller would."""
_ENV_KEYS = {
    "provider": "NEOCOMPUTE_PROVIDER",
    "free_only": "NEOCOMPUTE_FREE_ONLY",
    "spot": "NEOCOMPUTE_SPOT",
    "state_dir": "NEOCOMPUTE_STATE_DIR",
    "home": "NEOCOMPUTE_HOME",
}


def config_path() -> Path:
    return Path(os.environ.get(ENV_CONFIG, "~/.neocompute/config.toml")).expanduser()


def load_config_file(path: Path | None = None) -> dict[str, Any]:
    """Settings from the config file, minus those an environment variable overrides. ``{}`` if absent."""
    path = path or config_path()
    if not path.is_file():
        return {}
    import tomllib

    with open(path, "rb") as f:
        data = tomllib.load(f)
    if "storage" in data:  # the old name of ``home``
        data.setdefault("home", data.pop("storage"))
    return {k: v for k, v in data.items() if not (k in _ENV_KEYS and _ENV_KEYS[k] in os.environ)}


def _default_state_dir() -> Path:
    return Path(os.environ.get("NEOCOMPUTE_STATE_DIR", "~/.neocompute")).expanduser()


def _env_spot() -> bool | str:
    if os.environ.get("NEOCOMPUTE_SPOT", "").strip().lower() == "only":
        return "only"
    return _env_bool("NEOCOMPUTE_SPOT", False)


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = Field(default_factory=lambda: os.environ.get("NEOCOMPUTE_PROVIDER", "local"))
    """Default provider for functions and apps that do not name one. ``"auto"`` picks across providers."""

    auto_providers: list[str] | None = None
    """Providers ``"auto"`` may use, in order of preference. ``None`` means every registered provider that is set up."""

    free_only: bool = Field(default_factory=lambda: _env_bool("NEOCOMPUTE_FREE_ONLY", True))
    """Never spend money: use only free hardware, or free credits with room for
    the job's full timeout. Offers with unknown cost are rejected."""

    spot: bool | Literal["only"] = Field(default_factory=_env_spot)
    """Whether functions that don't say may run on spot machines: cheaper, but taken back at any time.
    ``True``: use spot when it is cheapest, on-demand otherwise. ``"only"``: never pay for on-demand."""

    state_dir: Path = Field(default_factory=_default_state_dir)
    """Directory for the SQLite job store and local provider data."""

    providers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """Provider-specific options, keyed by provider name."""

    home: str | None = Field(default_factory=lambda: os.environ.get("NEOCOMPUTE_HOME") or os.environ.get("NEOCOMPUTE_STORAGE"))
    """Your home: the one bucket (``s3://...``, ``gs://...``, ``hf://buckets/...``) every provider shares.
    It holds writable volumes, checkpoints that survive a change of provider, and job files."""

    storage_options: dict[str, Any] = Field(default_factory=dict)
    """fsspec options for ``home``, e.g. ``{"endpoint_url": ...}`` for S3-compatible services."""

    volumes_on: str | None = None
    """Where writable volumes live unless ``Volume(on=...)`` says otherwise: a provider name
    (``"modal"``, ``"huggingface"``: that provider's own storage) or a storage URL. ``None``: the home."""

    poll_interval: float = Field(default=1.0, gt=0)
    """Longest delay, in seconds, between job status polls."""

    max_attempts: int = Field(default=3, ge=1)
    """Attempts per call. After an infrastructure failure (crash, lost machine) the call is
    resubmitted to the next best offer that has not failed it yet; 1 turns failover off.
    Spot machines being taken back don't count: see ``max_preemptions``."""

    max_preemptions: int = Field(default=10, ge=0)
    """How often one call may lose its spot machine and go back to spot. After that it finishes on
    on-demand machines (``spot=True``) or fails (``spot="only"``)."""

    spot_wait: float = Field(default=1800.0, ge=0)
    """After losing a spot machine, how many seconds to keep looking when nothing can take the call."""

    keep_checkpoints: bool = False
    """Keep a call's checkpoints after it succeeds (they are always kept after a failure)."""

    @model_validator(mode="before")
    @classmethod
    def _old_names(cls, data: Any) -> Any:
        if isinstance(data, dict) and "storage" in data:  # the first release called the home ``storage``
            data = {**data, "home": data["storage"]}
            del data["storage"]
        return data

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
            inherited = os.environ.get(ENV_CLIENT_CONFIG)
            if inherited:
                import json

                _config = Config.model_validate(json.loads(inherited))
            else:
                _config = Config.model_validate(load_config_file())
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

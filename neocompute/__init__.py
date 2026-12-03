"""neocompute: run decorated Python functions on heterogeneous compute providers.

Attributes are loaded lazily so that the worker runtime, which imports
``neocompute.runtime.worker`` inside remote environments, only needs
``cloudpickle`` and not the client-side dependencies.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

__version__ = "0.1.0"

_EXPORTS: dict[str, str] = {
    "App": "neocompute.api.app",
    "Function": "neocompute.api.function",
    "FunctionCall": "neocompute.api.function",
    "Image": "neocompute.api.image",
    "Volume": "neocompute.api.volume",
    "VolumeInfo": "neocompute.api.volume",
    "list_volumes": "neocompute.api.volume",
    "GPU": "neocompute.core.resources",
    "ResourceSpec": "neocompute.core.resources",
    "ComputeOffer": "neocompute.core.resources",
    "Capabilities": "neocompute.core.resources",
    "Workload": "neocompute.core.workload",
    "JobHandle": "neocompute.core.job",
    "JobState": "neocompute.core.job",
    "JobStatus": "neocompute.core.job",
    "FailureKind": "neocompute.core.job",
    "Config": "neocompute.config",
    "configure": "neocompute.config",
    "get_config": "neocompute.config",
    "resolve_path": "neocompute.runtime.paths",
    "quotas": "neocompute.api.quotas",
    "plan": "neocompute.api.quotas",
    "login": "neocompute.credentials",
    "LoginResult": "neocompute.credentials",
    "QuotaStatus": "neocompute.core.quota",
    "QuotaPolicy": "neocompute.core.quota",
    "ArtifactRef": "neocompute.storage",
    "ArtifactStore": "neocompute.storage",
    "open_storage": "neocompute.storage",
    "ComputeError": "neocompute.errors",
    "ConfigError": "neocompute.errors",
    "UnsupportedCapabilityError": "neocompute.errors",
    "NoEligibleOfferError": "neocompute.errors",
    "InfrastructureError": "neocompute.errors",
    "FunctionTimeoutError": "neocompute.errors",
    "JobCancelledError": "neocompute.errors",
    "JobNotFoundError": "neocompute.errors",
    "RemoteError": "neocompute.errors",
}

_SUBMODULES = {"checkpoint"}

__all__ = sorted({*_EXPORTS, *_SUBMODULES})


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        value = importlib.import_module(f"neocompute.{name}")
        globals()[name] = value
        return value
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'neocompute' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


if TYPE_CHECKING:
    from neocompute.api.app import App
    from neocompute.api.function import Function, FunctionCall
    from neocompute.api.image import Image
    from neocompute.api.quotas import plan, quotas
    from neocompute import checkpoint
    from neocompute.api.volume import Volume, VolumeInfo, list_volumes
    from neocompute.config import Config, configure, get_config
    from neocompute.core.quota import QuotaPolicy, QuotaStatus
    from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
    from neocompute.core.resources import GPU, Capabilities, ComputeOffer, ResourceSpec
    from neocompute.core.workload import Workload
    from neocompute.errors import (
        ComputeError,
        ConfigError,
        FunctionTimeoutError,
        InfrastructureError,
        JobCancelledError,
        JobNotFoundError,
        NoEligibleOfferError,
        RemoteError,
        UnsupportedCapabilityError,
    )
    from neocompute.credentials import LoginResult, login
    from neocompute.runtime.paths import resolve_path
    from neocompute.storage import ArtifactRef, ArtifactStore, open_storage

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
    "FunctionCall": "neocompute.engine.call",
    "Image": "neocompute.api.image",
    "Secret": "neocompute.api.secret",
    "Retries": "neocompute.api.retries",
    "Cls": "neocompute.api.cls",
    "parameter": "neocompute.runtime.cls",
    "enter": "neocompute.runtime.cls",
    "exit": "neocompute.runtime.cls",
    "method": "neocompute.runtime.cls",
    "batched": "neocompute.api.pool",
    "concurrent": "neocompute.api.pool",
    "enable_output": "neocompute.engine.output",
    "Dict": "neocompute.runtime.kv",
    "Queue": "neocompute.runtime.kv",
    "forward": "neocompute.runtime.tunnel",
    "Tunnel": "neocompute.runtime.tunnel",
    "Cron": "neocompute.api.schedule",
    "Period": "neocompute.api.schedule",
    "is_local": "neocompute.runtime.context",
    "current_function_call_id": "neocompute.runtime.context",
    "current_input_id": "neocompute.runtime.context",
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
    "open_storage": "neocompute.storage",
    "ComputeError": "neocompute.errors",
    "ConfigError": "neocompute.errors",
    "UnsupportedCapabilityError": "neocompute.errors",
    "NoEligibleOfferError": "neocompute.errors",
    "InfrastructureError": "neocompute.errors",
    "PreemptedError": "neocompute.errors",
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
    from neocompute.api.function import Function
    from neocompute.engine.call import FunctionCall
    from neocompute.api.image import Image
    from neocompute.api.secret import Secret
    from neocompute.api.retries import Retries
    from neocompute.api.cls import Cls
    from neocompute.api.pool import batched, concurrent
    from neocompute.api.schedule import Cron, Period
    from neocompute.engine.output import enable_output
    from neocompute.runtime.cls import enter, exit, method, parameter
    from neocompute.runtime.context import current_function_call_id, current_input_id, is_local
    from neocompute.runtime.kv import Dict, Queue
    from neocompute.runtime.tunnel import Tunnel, forward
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
        PreemptedError,
        RemoteError,
        UnsupportedCapabilityError,
    )
    from neocompute.credentials import LoginResult, login
    from neocompute.runtime.paths import resolve_path
    from neocompute.storage import open_storage

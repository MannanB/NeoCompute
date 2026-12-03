"""Resource requirements, provider offers and provider capabilities."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_TIMEOUT = 3600


class GPU(BaseModel):
    """A GPU requirement. ``min_vram`` is per GPU, in GB."""

    model_config = ConfigDict(frozen=True)

    count: int = Field(default=1, ge=1)
    type: str | None = None
    min_vram: float | None = Field(default=None, gt=0)

    @classmethod
    def coerce(cls, value: Any) -> GPU | None:
        """Accept ``None``, ``True``, a count, ``"T4"``, ``"A100:2"`` or a ``GPU``."""
        if value is None or value is False:
            return None
        if isinstance(value, GPU):
            return value
        if value is True:
            return cls()
        if isinstance(value, int):
            return cls(count=value) if value > 0 else None
        if isinstance(value, str):
            name, _, count = value.partition(":")
            return cls(type=name.strip() or None, count=int(count) if count else 1)
        raise TypeError(f"Cannot interpret {value!r} as a GPU requirement")


class ResourceSpec(BaseModel):
    """What a workload needs. ``None`` means no requirement."""

    model_config = ConfigDict(frozen=True)

    gpu: GPU | None = None
    cpu: float | None = Field(default=None, gt=0)
    memory_gb: float | None = Field(default=None, gt=0)
    timeout: int = Field(default=DEFAULT_TIMEOUT, gt=0)
    """Seconds of wall-clock time before the job is stopped."""


class GPUOffer(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: str
    count: int = Field(ge=1)
    vram_gb: float | None = None
    """Per-GPU memory; ``None`` if unknown."""


def _gpu_tokens(name: str) -> list[str]:
    tokens = re.findall(r"[A-Z0-9]+", name.upper())
    return [t for t in tokens if t not in {"NVIDIA", "TESLA", "GEFORCE", "AMD"}]


def gpu_type_matches(wanted: str, offered: str) -> bool:
    """``"A100"`` matches ``"NVIDIA A100-SXM4-80GB"`` but ``"A10"`` does not."""
    want = "".join(_gpu_tokens(wanted))
    tokens = _gpu_tokens(offered)
    if not want:
        return False
    for start in range(len(tokens)):
        joined, boundaries = "", set()
        for token in tokens[start:]:
            joined += token
            boundaries.add(len(joined))
        if joined.startswith(want):
            end = len(want)
            if end in boundaries or not joined[end].isdigit():
                return True
    return False


class ComputeOffer(BaseModel):
    """A unit of hardware a provider can run a workload on."""

    model_config = ConfigDict(frozen=True)

    provider: str
    name: str
    gpu: GPUOffer | None = None
    cpu: float | None = None
    memory_gb: float | None = None
    price_per_hour: float | None = None
    """USD per hour. ``0`` means free; ``None`` means unknown."""
    max_timeout: int | None = None
    """Longest job the offer allows, in seconds; ``None`` means no limit."""
    available: bool = True

    @property
    def is_free(self) -> bool:
        return self.price_per_hour == 0

    def mismatches(self, spec: ResourceSpec) -> list[str]:
        """Reasons this offer cannot satisfy ``spec``. Unknown values do not satisfy a requirement."""
        reasons: list[str] = []
        if not self.available:
            reasons.append("unavailable")
        if spec.gpu is not None:
            if self.gpu is None:
                reasons.append("no GPU")
            else:
                if self.gpu.count < spec.gpu.count:
                    reasons.append(f"{self.gpu.count} GPU(s) < {spec.gpu.count}")
                if spec.gpu.type and not gpu_type_matches(spec.gpu.type, self.gpu.type):
                    reasons.append(f"GPU type {self.gpu.type!r} is not {spec.gpu.type!r}")
                if spec.gpu.min_vram is not None:
                    if self.gpu.vram_gb is None:
                        reasons.append("GPU memory unknown")
                    elif self.gpu.vram_gb < spec.gpu.min_vram:
                        reasons.append(f"{self.gpu.vram_gb:g} GB VRAM < {spec.gpu.min_vram:g} GB")
        if spec.cpu is not None and (self.cpu is None or self.cpu < spec.cpu):
            reasons.append(f"CPU {self.cpu} < {spec.cpu:g}")
        if spec.memory_gb is not None and (self.memory_gb is None or self.memory_gb < spec.memory_gb):
            reasons.append(f"memory {self.memory_gb} GB < {spec.memory_gb:g} GB")
        if self.max_timeout is not None and spec.timeout > self.max_timeout:
            reasons.append(f"timeout {spec.timeout}s > limit {self.max_timeout}s")
        return reasons

    def satisfies(self, spec: ResourceSpec) -> bool:
        return not self.mismatches(spec)


class Capabilities(BaseModel):
    """What a provider supports. Anything ``False`` is explicitly unsupported."""

    model_config = ConfigDict(frozen=True)

    gpu: bool = False
    custom_images: bool = False
    """Can install pip packages and choose the Python version."""
    code_mounts: bool = False
    volumes: bool = False
    secrets: bool = False
    cancellation: bool = False
    logs: bool = False
    quota_discovery: bool = False
    max_timeout: int | None = None
    max_concurrency: int | None = None
    notes: tuple[str, ...] = ()

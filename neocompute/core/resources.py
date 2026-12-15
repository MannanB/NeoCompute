"""Resource requirements, provider offers and provider capabilities."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_TIMEOUT = 3600
SPOT_PREFIX = "spot/"
"""Starts the name of every spot offer: ``spot/t4`` is the spot version of ``t4``."""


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
    """Seconds of wall-clock time before the job is stopped. Each attempt gets all of it."""
    spot: bool | None = None
    """``True``: run only on spot machines. ``False``: never on spot. ``None``: ``Config.spot``."""

    @field_validator("spot", mode="before")
    @classmethod
    def _spot_only(cls, value: Any) -> Any:
        return True if value == "only" else value  # older spelling of True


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


GPU_FAMILIES: tuple[str, ...] = (
    "B300", "B200", "H200", "H100", "MI300X", "A100", "L40S", "L40", "L4", "A10", "A40",
    "RTX PRO 6000", "RTX 6000", "RTX 5090", "RTX 5080", "RTX 4090", "RTX 4080", "RTX 4070", "RTX 4000",
    "RTX 3090", "RTX 3080", "RTX 3070", "RTX 2000", "A6000", "A5000", "A4500", "A4000", "V100", "T4", "P100", "P4", "K80",
)  # fmt: skip
"""Known GPU models, most specific first where one name is a prefix of another (L40S before L40)."""

_GPU_NOISE = re.compile(r"^(\d+GB|SXM\d*|PCIE|NVL|HBM\d*E?)$")


def gpu_family(name: str) -> str:
    """The GPU model without vendor or memory variant: ``"NVIDIA A100-SXM4-80GB"`` -> ``"A100"``.

    ``A10G`` counts as ``A10``. Unknown models keep their own name, cleaned up.
    """
    for family in GPU_FAMILIES:
        if gpu_type_matches(family, name):
            return family
    tokens = [t for t in _gpu_tokens(name) if not _GPU_NOISE.match(t)]
    return " ".join(tokens) or name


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
    cpu_price_per_hour: float = 0.0
    """Extra USD per requested CPU core per hour, for providers that bill CPU separately."""
    memory_price_per_gb_hour: float = 0.0
    """Extra USD per requested GB of memory per hour."""
    quota: str | None = None
    """Name of the provider's free credit this offer draws on (see ``QuotaPolicy``), if any."""
    max_timeout: int | None = None
    """Longest job the offer allows, in seconds; ``None`` means no limit."""
    max_timeout_reason: str | None = None
    """Set when ``max_timeout`` is what is left of an allowance that can't be overdrawn:
    "2.5 free GPU hours left this week"."""
    available: bool = True
    unavailable_reason: str | None = None
    """Why ``available`` is false, e.g. no GPU quota in the region."""
    cloud: str | None = None
    """Which of the provider's clouds runs it, where a provider has several: ``"secure"`` (the provider's
    own or certified datacenters) or ``"community"`` (machines run by individual hosts)."""
    spot: bool = False
    """A spare machine the provider can take back at any time, at a lower price."""
    stock: str | None = None
    """How much of this hardware is free right now, where the provider says: ``"high"``, ``"medium"`` or ``"low"``."""

    @property
    def base_name(self) -> str:
        """The name without ``spot/``: the same hardware on demand."""
        return self.name.removeprefix(SPOT_PREFIX) if self.spot else self.name

    @property
    def is_free(self) -> bool:
        """Costs nothing and draws on no quota."""
        return self.price_per_hour == 0 and self.cpu_price_per_hour == 0 and self.memory_price_per_gb_hour == 0 and self.quota is None

    def hourly_cost(self, spec: ResourceSpec) -> float | None:
        """List price per hour for ``spec`` in USD; ``None`` if unknown.

        Unrequested CPU and memory are priced at 1 core and 1 GB, which
        overestimates small containers on usage-billed providers.
        """
        if self.price_per_hour is None:
            return None
        return (
            self.price_per_hour
            + self.cpu_price_per_hour * (spec.cpu or 1.0)
            + self.memory_price_per_gb_hour * (spec.memory_gb or 1.0)
        )

    def max_cost(self, spec: ResourceSpec) -> float | None:
        """Cost if the job runs until its timeout."""
        hourly = self.hourly_cost(spec)
        return None if hourly is None else hourly * spec.timeout / 3600

    def mismatches(self, spec: ResourceSpec) -> list[str]:
        """Reasons this offer cannot satisfy ``spec``. Unknown values do not satisfy a requirement."""
        reasons: list[str] = []
        if not self.available:
            reasons.append(self.unavailable_reason or "unavailable")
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
            why = f" ({self.max_timeout_reason})" if self.max_timeout_reason else ""
            reasons.append(f"timeout {spec.timeout}s > limit {self.max_timeout}s{why}")
        return reasons

    def satisfies(self, spec: ResourceSpec) -> bool:
        return not self.mismatches(spec)


class Capabilities(BaseModel):
    """What a provider supports. The first group is the provider contract (``neocompute.providers.base``),
    so it defaults to ``True``: a provider states only what it can't do."""

    model_config = ConfigDict(frozen=True)

    custom_images: bool = True
    """Can install pip packages and choose the Python version."""
    code_mounts: bool = True
    volumes: bool = True
    secrets: bool = True
    cancellation: bool = True
    logs: bool = True

    gpu: bool = False
    spot: bool = False
    """Has spot offers."""
    max_timeout: int | None = None
    max_concurrency: int | None = None
    notes: tuple[str, ...] = ()

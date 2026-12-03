"""Inspect free allowances and where a job would run."""

from __future__ import annotations

from neocompute._sync import run_sync
from neocompute.core.quota import QuotaStatus
from neocompute.core.resources import GPU, ResourceSpec
from neocompute.core.scheduler import Plan, get_scheduler


def quotas(provider: str | None = None) -> list[QuotaStatus]:
    """Quota status for ``provider``, or for every usable provider."""
    return run_sync(get_scheduler().quotas(provider))


def plan(
    *,
    gpu: GPU | int | str | bool | None = None,
    cpu: float | None = None,
    memory: float | None = None,
    timeout: int = 3600,
    provider: str | None = None,
) -> Plan:
    """Where a job with these requirements would run, without submitting it.

    ``plan.candidates`` is ranked best first; ``plan.explain()`` lists rejected offers and why.
    """
    spec = ResourceSpec(gpu=GPU.coerce(gpu), cpu=cpu, memory_gb=memory, timeout=timeout)
    return run_sync(get_scheduler().plan(spec, provider))

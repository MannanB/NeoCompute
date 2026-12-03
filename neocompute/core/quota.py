"""Quota tracking: free GPU hours, monthly credits and similar allowances.

A provider declares ``QuotaPolicy``s, for example Kaggle's weekly GPU hours
or Modal's monthly credit. Usage in the current window comes from:

* the provider, when it reports usage (``Provider.live_usage``, e.g.
  Modal's billing summary), plus what neocompute jobs consumed during the
  provider's reporting lag; otherwise
* the local job store: what finished neocompute jobs consumed.

Jobs still running also hold a reservation sized for their full timeout,
so that a batch of jobs submitted together cannot overrun the quota
between them. Everything rounds toward using less quota than allowed.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from neocompute.core.resources import ComputeOffer, ResourceSpec

if TYPE_CHECKING:
    from neocompute.core.state import StateStore
    from neocompute.providers.base import Provider

log = logging.getLogger("neocompute.quota")

Period = Literal["monthly", "weekly", "rolling_7d", "daily", "none"]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class QuotaPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    """Quota name; offers refer to it through ``ComputeOffer.quota``."""
    unit: Literal["gpu_hours", "usd"]
    limit: float = Field(ge=0)
    period: Period
    reset_weekday: int = Field(default=0, ge=0, le=6)
    """For ``weekly``: day the quota resets at 00:00 UTC (0 = Monday)."""
    reporting_lag_seconds: int = 0
    """How far behind the provider's own usage figures may be."""
    starts_at: datetime | None = None
    """For ``none``: count usage from this moment (e.g. when a credit balance was read)."""
    expires_at: datetime | None = None
    """The allowance ends here (e.g. trial credit). After it, nothing is left; jobs that could
    still run then are not covered."""
    hard: bool = False
    """The allowance is the only way to pay: a job it cannot cover is rejected even with
    ``free_only`` off, instead of counting as paid (e.g. Colab compute units)."""

    def window_start(self, now: datetime | None = None) -> datetime | None:
        now = now or _utcnow()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if self.period == "monthly":
            return midnight.replace(day=1)
        if self.period == "weekly":
            return midnight - timedelta(days=(now.weekday() - self.reset_weekday) % 7)
        if self.period == "rolling_7d":
            return now - timedelta(days=7)
        if self.period == "daily":
            return midnight
        return self.starts_at

    def resets_at(self, now: datetime | None = None) -> datetime | None:
        now = now or _utcnow()
        start = self.window_start(now)
        if start is None:
            return None
        if self.period == "monthly":
            return (start + timedelta(days=32)).replace(day=1)
        if self.period == "weekly":
            return start + timedelta(days=7)
        if self.period == "daily":
            return start + timedelta(days=1)
        return None  # rolling: usage ages out gradually; none: never resets

    def rate(self, offer: ComputeOffer, spec: ResourceSpec) -> float:
        """Quota units used per hour of running ``spec`` on ``offer``."""
        if self.unit == "gpu_hours":
            return 1.0 if offer.gpu is not None else 0.0
        return offer.hourly_cost(spec) or 0.0


class QuotaStatus(BaseModel):
    provider: str
    name: str
    unit: str
    limit: float
    used: float
    reserved: float
    resets_at: datetime | None
    source: Literal["provider", "local"]
    expires_at: datetime | None = None

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and _utcnow() >= self.expires_at

    @property
    def remaining(self) -> float:
        if self.expired:
            return 0.0
        return max(0.0, self.limit - self.used - self.reserved)


class QuotaTracker:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def status(self, provider: Provider) -> list[QuotaStatus]:
        policies = provider.quota_policies()
        if not policies:
            return []
        live: dict[str, float] = {}
        try:
            live = await provider.live_usage()
        except Exception as exc:  # usage reporting is best-effort; fall back to local tracking
            log.warning("Could not read %s usage, using local tracking: %s", provider.name, exc)
        return [self._status(provider.name, policy, live.get(policy.name)) for policy in policies]

    def _status(self, provider: str, policy: QuotaPolicy, live_used: float | None) -> QuotaStatus:
        now = _utcnow()
        since = policy.window_start(now)
        reserved = self.store.quota_reserved(provider, policy.name)
        if live_used is not None:
            lag_start = now - timedelta(seconds=policy.reporting_lag_seconds)
            if since is not None:
                lag_start = max(lag_start, since)
            used = live_used + self.store.quota_consumed(provider, policy.name, lag_start)
            source: Literal["provider", "local"] = "provider"
        else:
            used = self.store.quota_consumed(provider, policy.name, since)
            source = "local"
        return QuotaStatus(
            provider=provider,
            name=policy.name,
            unit=policy.unit,
            limit=policy.limit,
            used=used,
            reserved=reserved,
            resets_at=policy.resets_at(now),
            source=source,
            expires_at=policy.expires_at,
        )


async def quota_report(providers: list[Provider], store: StateStore) -> list[QuotaStatus]:
    tracker = QuotaTracker(store)
    results = await asyncio.gather(*(tracker.status(p) for p in providers))
    return [status for group in results for status in group]

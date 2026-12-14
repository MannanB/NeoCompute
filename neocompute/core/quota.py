"""Free credits: how much is left, so that jobs use them before anything that costs money.

A provider declares ``QuotaPolicy``s, for example Modal's monthly credit. Usage in the current window comes from:

* the provider, when it reports usage (``Provider.live_usage``, e.g.
  Modal's billing summary), plus what neocompute jobs consumed during the
  provider's reporting lag; otherwise
* the local job store: what finished neocompute jobs consumed.

Jobs still running also hold a reservation sized for their full timeout,
so that a batch of jobs submitted together cannot overrun the quota
between them. Everything rounds toward using less quota than allowed.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from neocompute.core.state import StateStore
    from neocompute.providers.base import Provider

log = logging.getLogger("neocompute.quota")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class QuotaPolicy(BaseModel):
    """A free credit, in USD."""

    model_config = ConfigDict(frozen=True)

    name: str
    """Offers refer to it through ``ComputeOffer.quota``."""
    limit: float = Field(ge=0)
    period: Literal["monthly", "once"] = "monthly"
    """``monthly``: refills on the 1st (UTC). ``once``: a balance that is never refilled, like trial credit."""
    starts_at: datetime | None = None
    """For ``once``: count usage from this moment (when the balance was read)."""
    expires_at: datetime | None = None
    """The credit ends here. After it, nothing is left; jobs that could still run then are not covered."""
    reporting_lag_seconds: int = 0
    """How far behind the provider's own usage figures may be."""

    def window_start(self, now: datetime | None = None) -> datetime | None:
        if self.period == "once":
            return self.starts_at
        return (now or _utcnow()).replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def resets_at(self, now: datetime | None = None) -> datetime | None:
        if self.period == "once":
            return None
        start = self.window_start(now)
        assert start is not None
        return (start + timedelta(days=32)).replace(day=1)


class QuotaStatus(BaseModel):
    """How much of a credit is left, in USD."""

    provider: str
    name: str
    limit: float
    used: float
    reserved: float
    """Held for running jobs, as if each ran until its timeout."""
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
            limit=policy.limit,
            used=used,
            reserved=reserved,
            resets_at=policy.resets_at(now),
            source=source,
            expires_at=policy.expires_at,
        )

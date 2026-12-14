"""What jobs cost, where it went, and who paid.

Cost is the hours a job ran times its hourly price. Every job is paid by one of:

* ``free``: the hardware costs nothing (this machine, or one you reach over SSH);
* ``credits``: list price, covered by a provider's free credit;
* ``you``: real money;
* ``unknown``: the provider gave no price. Counted separately, never as zero.

``spend`` reads only the job history on this machine, so it is fast and works
offline. It is an estimate: start-up time, storage and taxes are on your provider's
bill and not here. ``credits`` asks the providers what they say is left.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from neocompute import __version__
from neocompute.admin._common import store_of, timed
from neocompute.config import Config, config_path, get_config
from neocompute.core.job import FailureKind, JobState
from neocompute.core.quota import QuotaTracker
from neocompute.core.resources import gpu_family
from neocompute.core.state import JobRecord
from neocompute.providers import auto_provider_names, available_providers, get_provider, provider_availability

log = logging.getLogger("neocompute.admin")

ACTIVE = (JobState.SUBMITTING, JobState.PENDING, JobState.RUNNING)
GROUPS = ("provider", "function", "gpu")


def run_time(record: JobRecord, now: datetime) -> float:
    """Seconds the job has run: its recorded runtime once finished; while running, since it was
    first seen running; nothing while it waits in a provider's queue."""
    if record.runtime_seconds is not None:
        return record.runtime_seconds
    if record.state is JobState.RUNNING:
        return max(0.0, (now - (record.started_at or record.created_at)).total_seconds())
    return 0.0


def paid_by(record: JobRecord) -> str:
    if record.price is None:
        return "unknown"
    if record.price == 0:
        return "free"
    return "credits" if record.quota_name else "you"


def _group(record: JobRecord, by: str) -> str:
    if by == "provider":
        return record.provider
    if by == "function":
        return record.function or "(unnamed)"
    return gpu_family(record.offer.gpu.type) if record.offer and record.offer.gpu else "CPU"


def _row(**extra: Any) -> dict[str, Any]:
    return {
        **extra,
        "jobs": 0, "active": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "preempted": 0,
        "hours": 0.0, "gpu_hours": 0.0, "usd": 0.0, "paid_usd": 0.0, "credits_usd": 0.0, "unknown_cost_jobs": 0,
    }  # fmt: skip


def _add(row: dict[str, Any], record: JobRecord, now: datetime) -> None:
    hours = run_time(record, now) / 3600
    if record.state in ACTIVE:
        outcome = "active"
    elif record.failure is FailureKind.PREEMPTED:
        outcome = "preempted"  # expected on spot, and the call went on elsewhere: not a failure
    else:
        outcome = record.state.value
    row["jobs"] += 1
    row[outcome] += 1
    row["hours"] += hours
    if record.offer is not None and record.offer.gpu is not None:
        row["gpu_hours"] += hours * record.offer.gpu.count
    if record.price is None:
        row["unknown_cost_jobs"] += record.offer is not None and record.handle is not None
        return
    cost = record.price * hours
    row["usd"] += cost
    if paid_by(record) == "you":
        row["paid_usd"] += cost
    elif paid_by(record) == "credits":
        row["credits_usd"] += cost


def spend(days: float = 30, config: Config | None = None, calls: int = 10) -> dict[str, Any]:
    """Jobs, hours and cost over the last ``days`` calendar days (UTC, today included).

    ``totals``; ``daily``, one row per day with ``by_provider`` costs; ``groups``, the same figures per
    provider, function and GPU model, most expensive first; ``calls``, the most expensive calls with all
    their attempts added up; ``now``, what running jobs cost per hour; and ``month``, this calendar month.
    """
    now = datetime.now(timezone.utc)
    days = int(min(max(1, math.ceil(days)), 366))
    first = (now - timedelta(days=days - 1)).date()
    records = store_of(config).list_jobs(limit=1_000_000)

    totals, month = _row(), _row()
    daily = {(first + timedelta(days=i)).isoformat(): _row(by_provider={}) for i in range(days)}
    groups: dict[str, dict[str, dict[str, Any]]] = {by: {} for by in GROUPS}
    by_call: dict[str, dict[str, Any]] = {}
    running = [r for r in records if r.state is JobState.RUNNING]
    for record in records:
        if record.created_at >= now.replace(day=1, hour=0, minute=0, second=0, microsecond=0):
            _add(month, record, now)
        day = daily.get(record.created_at.astimezone(timezone.utc).date().isoformat())
        if day is None:
            continue
        _add(totals, record, now)
        _add(day, record, now)
        cost = (record.price or 0.0) * run_time(record, now) / 3600
        if cost:
            day["by_provider"][record.provider] = day["by_provider"].get(record.provider, 0.0) + cost
        for by in GROUPS:
            key = _group(record, by)
            _add(groups[by].setdefault(key, _row(name=key)), record, now)
        call_id = record.call_id or record.job_id
        # Newest first, so the first record seen is the call's last attempt.
        call = by_call.setdefault(call_id, _row(call_id=call_id, job_id=record.job_id, function=record.function,
                                                state=record.state.value, created_at=None, providers=[]))  # fmt: skip
        _add(call, record, now)
        call["created_at"] = record.created_at.astimezone(timezone.utc).isoformat()
        if record.provider not in call["providers"]:
            call["providers"].insert(0, record.provider)

    finished = totals["succeeded"] + totals["failed"]
    return {
        "days": days,
        "since": first.isoformat(),
        "totals": {**totals, "success_rate": totals["succeeded"] / finished if finished else None},
        "daily": [{"date": date, **row} for date, row in daily.items()],
        "groups": {
            by: sorted(rows.values(), key=lambda r: (-r["usd"], -r["hours"], r["name"])) for by, rows in groups.items()
        },
        "calls": sorted((c for c in by_call.values() if c["usd"] > 0), key=lambda c: -c["usd"])[:calls],
        "now": {
            "running": len(running),
            "usd_per_hour": sum(r.price or 0.0 for r in running),
            "paid_usd_per_hour": sum(r.price or 0.0 for r in running if paid_by(r) == "you"),
        },
        "month": month,
    }


async def credits(config: Config | None = None) -> list[dict[str, Any]]:
    """Each provider set up here, with its free credits and, where it reports one, this month's bill."""
    config = config or get_config()
    tracker = QuotaTracker(store_of(config))

    async def one(name: str) -> dict[str, Any]:
        entry: dict[str, Any] = {"provider": name, "credits": [], "billing": None, "error": None}
        try:
            provider = get_provider(name, config)
            statuses = await timed(tracker.status(provider), f"{name} credits")
            entry["credits"] = [{**q.model_dump(mode="json"), "remaining": q.remaining} for q in statuses]
        except (Exception, SystemExit) as exc:  # one provider's billing API must not hide the others
            entry["error"] = f"{type(exc).__name__}: {exc}"
            return entry
        try:
            entry["billing"] = await timed(provider.billing(), f"{name} billing")
        except (Exception, SystemExit) as exc:
            log.warning("Could not read %s billing: %s", name, exc)
        return entry

    ready = [name for name in available_providers() if provider_availability(name, config) is None]
    return list(await asyncio.gather(*(one(name) for name in ready)))


def summary(config: Config | None = None) -> dict[str, Any]:
    """Where things stand on this machine: version, the main settings and how many jobs there are."""
    config = config or get_config()
    store = store_of(config)
    return {
        "version": __version__,
        "state_dir": str(config.state_dir),
        "config_file": str(config_path()) if config_path().is_file() else None,
        "default_provider": config.provider,
        "auto_providers": auto_provider_names(config),
        "free_only": config.free_only,
        "spot": config.spot,
        "home": config.home,
        "total_jobs": store.count_jobs(),
        "running": len(store.all_unfinished()),
    }

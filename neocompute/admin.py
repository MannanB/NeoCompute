"""Operations behind the command line and the dashboard.

Everything here returns plain, JSON-ready dicts and lists, and works from a
fresh process: jobs come from the SQLite store and providers are rebuilt
from the configuration.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from neocompute import __version__
from neocompute.config import Config, config_path, get_config
from neocompute.core.job import JobState
from neocompute.core.state import JobRecord, StateStore, get_store
from neocompute.errors import JobNotFoundError, UnsupportedCapabilityError
from neocompute.providers import AUTO, available_providers, get_provider, provider_availability

log = logging.getLogger("neocompute.admin")


def _store(config: Config | None = None) -> StateStore:
    return get_store((config or get_config()).state_dir)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def job_dict(record: JobRecord) -> dict[str, Any]:
    offer = record.offer
    gpu = offer.gpu if offer else None
    end = record.finished_at or (None if not record.state.is_terminal else record.updated_at)
    duration = record.runtime_seconds
    if duration is None:
        duration = ((end or datetime.now(timezone.utc)) - record.created_at).total_seconds()
    return {
        "job_id": record.job_id,
        "call_id": record.call_id or record.job_id,
        "attempt": record.attempt,
        "function": record.function,
        "provider": record.provider,
        "offer": offer.name if offer else None,
        "gpu": f"{gpu.count}x {gpu.type}" if gpu else None,
        "price_per_hour": offer.price_per_hour if offer else None,
        "metered": bool(offer and (offer.cpu_price_per_hour or offer.memory_price_per_gb_hour)),
        "state": record.state.value,
        "failure": record.failure.value if record.failure else None,
        "exit_code": record.exit_code,
        "message": record.message,
        "quota": record.quota_name,
        "consumed": record.consumed,
        "reserved": record.reserved if not record.state.is_terminal else 0.0,
        "timeout": record.timeout,
        "duration_seconds": duration,
        "volumes": record.writable_volumes,
        "created_at": _iso(record.created_at),
        "updated_at": _iso(record.updated_at),
        "finished_at": _iso(record.finished_at),
    }


def find_job(identifier: str, config: Config | None = None) -> JobRecord:
    """A job by job id, or the latest attempt of a call by call id."""
    store = _store(config)
    if identifier.startswith("call-"):
        attempts = store.call_jobs(identifier)
        if not attempts:
            raise JobNotFoundError(identifier)
        return attempts[-1]
    return store.get_job(identifier)


# Jobs


async def refresh_job(record: JobRecord, config: Config | None = None) -> JobRecord:
    """Ask the provider for the job's state and record it. Errors leave the record as it was."""
    config = config or get_config()
    if record.state.is_terminal or record.handle is None:
        return record
    try:
        status = await get_provider(record.provider, config).status(record.handle)
    except Exception as exc:
        log.debug("Could not refresh %s: %s", record.job_id, exc)
        return record
    if status.state != record.state or status.state.is_terminal:
        _store(config).update_status(record.job_id, status)
        return _store(config).get_job(record.job_id)
    return record


async def refresh_unfinished(config: Config | None = None, limit: int = 50) -> int:
    """Refresh unfinished jobs (at most ``limit``, oldest first); returns how many changed."""
    config = config or get_config()
    records = _store(config).all_unfinished()[:limit]
    updated = await asyncio.gather(*(refresh_job(r, config) for r in records))
    return sum(1 for old, new in zip(records, updated) if old.state != new.state)


def list_jobs(
    *,
    state: str | None = None,
    provider: str | None = None,
    function: str | None = None,
    limit: int = 100,
    config: Config | None = None,
) -> list[dict[str, Any]]:
    records = _store(config).list_jobs(
        state=JobState(state) if state else None, provider=provider, function=function, limit=limit
    )
    return [job_dict(r) for r in records]


async def job_detail(identifier: str, config: Config | None = None) -> dict[str, Any]:
    record = await refresh_job(find_job(identifier, config), config)
    detail = job_dict(record)
    detail["attempts"] = [job_dict(r) for r in _store(config).call_jobs(record.call_id or record.job_id)]
    detail["handle"] = record.handle.model_dump(mode="json") if record.handle else None
    detail["error"] = await _remote_error(record, config) if record.state is JobState.FAILED else None
    return detail


async def _remote_error(record: JobRecord, config: Config | None) -> dict[str, Any] | None:
    """The failure the worker recorded in ``result.pkl``: type, message and traceback, if any.

    Only the outer result dict is unpickled; it holds strings, and the
    exception object itself stays as bytes.
    """
    from neocompute.runtime import serialization
    from neocompute.runtime.worker import RESULT_FILE

    if record.handle is None:
        return None
    try:
        outputs = await get_provider(record.provider, config or get_config()).fetch_outputs(record.handle, [RESULT_FILE])
        result = serialization.loads(outputs[RESULT_FILE]) if RESULT_FILE in outputs else None
    except Exception as exc:
        log.debug("Could not read the result of %s: %s", record.job_id, exc)
        return None
    if not isinstance(result, dict) or result.get("ok", True):
        return None
    return {k: result.get(k) for k in ("stage", "exc_type", "message", "traceback")}


async def job_logs(identifier: str, config: Config | None = None) -> str:
    record = find_job(identifier, config)
    if record.handle is None:
        return ""
    return await get_provider(record.provider, config or get_config()).logs(record.handle)


async def cancel_job(identifier: str, config: Config | None = None) -> dict[str, Any]:
    config = config or get_config()
    record = find_job(identifier, config)
    if record.handle is None or record.state.is_terminal:
        return job_dict(record)
    provider = get_provider(record.provider, config)
    await provider.cancel(record.handle)
    _store(config).update_status(record.job_id, await provider.status(record.handle))
    return job_dict(_store(config).get_job(record.job_id))


async def cleanup(
    *,
    older_than: timedelta = timedelta(days=7),
    identifier: str | None = None,
    forget: bool = False,
    config: Config | None = None,
) -> list[str]:
    """Release provider resources of finished jobs (job files, remote bundles, instances).

    With ``identifier``, only that job, running or not (cancelled first if possible).
    With ``forget``, the jobs are also removed from the local history.
    """
    config = config or get_config()
    store = _store(config)
    if identifier:
        records = [find_job(identifier, config)]
    else:
        cutoff = datetime.now(timezone.utc) - older_than
        records = [r for r in store.list_jobs(limit=100_000) if r.state.is_terminal and r.updated_at < cutoff]
    cleaned: list[str] = []
    for record in records:
        if record.handle is not None:
            try:
                await get_provider(record.provider, config).cleanup(record.handle)
            except UnsupportedCapabilityError as exc:
                log.warning("%s: %s", record.job_id, exc)
            except Exception as exc:
                log.warning("Could not clean up %s: %s", record.job_id, exc)
                continue
        if forget:
            store.delete_job(record.job_id)
        cleaned.append(record.job_id)
    return cleaned


# Providers, quotas, volumes


def _caps(caps: Any) -> dict[str, Any]:
    return caps.model_dump(mode="json")


async def providers_overview(config: Config | None = None, with_offers: bool = True) -> list[dict[str, Any]]:
    config = config or get_config()
    auto = list(config.auto_providers) if config.auto_providers is not None else available_providers()

    async def one(name: str) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": name,
            "in_auto": name in auto,
            "default": name == config.provider,
            "available": False,
            "reason": provider_availability(name, config),
            "capabilities": None,
            "offers": [],
        }
        if entry["reason"] is not None:
            return entry
        try:
            provider = get_provider(name, config)
            entry["capabilities"] = _caps(provider.capabilities())
            if with_offers and (entry["in_auto"] or entry["default"]):  # only providers you use are queried
                entry["offers"] = [o.model_dump(mode="json") for o in await provider.offers()]
            entry["available"] = True
        except Exception as exc:
            entry["reason"] = f"{type(exc).__name__}: {exc}"
        return entry

    return list(await asyncio.gather(*(one(n) for n in available_providers())))


async def quotas_overview(config: Config | None = None) -> list[dict[str, Any]]:
    from neocompute.core.scheduler import Scheduler

    statuses = await Scheduler(config or get_config()).quotas(AUTO)
    return [{**s.model_dump(mode="json"), "remaining": s.remaining} for s in statuses]


async def plan_overview(
    *,
    gpu: Any = None,
    cpu: float | None = None,
    memory: float | None = None,
    timeout: int = 3600,
    provider: str | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    from neocompute.core.resources import GPU, ResourceSpec
    from neocompute.core.scheduler import TIER_NAMES, Scheduler

    spec = ResourceSpec(gpu=GPU.coerce(gpu), cpu=cpu, memory_gb=memory, timeout=timeout)
    plan = await Scheduler(config or get_config()).plan(spec, provider or AUTO)
    return {
        "candidates": [
            {
                "provider": c.provider.name,
                "offer": c.offer.name,
                "tier": TIER_NAMES[c.tier],
                "hourly_cost": c.hourly_cost,
                "quota": c.quota.name if c.quota else None,
            }
            for c in plan.candidates
        ],
        "rejected": plan.rejected,
        "busy": plan.busy,
    }


def volumes_overview() -> list[dict[str, Any]]:
    from neocompute.api.volume import list_volumes

    return [v.model_dump(mode="json") for v in list_volumes()]


# Summary


def summary(config: Config | None = None) -> dict[str, Any]:
    """Counts and spend over the last 30 days, and jobs per day for the last 14."""
    config = config or get_config()
    records = _store(config).list_jobs(limit=100_000)
    now = datetime.now(timezone.utc)
    recent = [r for r in records if r.created_at >= now - timedelta(days=30)]
    by_state: dict[str, int] = {}
    for r in recent:
        by_state[r.state.value] = by_state.get(r.state.value, 0) + 1
    by_provider: dict[str, dict[str, float]] = {}
    for r in recent:
        entry = by_provider.setdefault(r.provider, {"jobs": 0, "hours": 0.0, "failed": 0})
        entry["jobs"] += 1
        entry["hours"] += (r.runtime_seconds or 0) / 3600
        entry["failed"] += r.state is JobState.FAILED
    spend = 0.0
    for r in recent:
        if r.offer and r.offer.price_per_hour and r.runtime_seconds:
            spend += r.offer.price_per_hour * r.runtime_seconds / 3600
    days = [(now - timedelta(days=i)).date() for i in range(13, -1, -1)]
    daily = {d.isoformat(): {"succeeded": 0, "failed": 0, "other": 0} for d in days}
    for r in recent:
        key = r.created_at.astimezone(timezone.utc).date().isoformat()
        if key in daily:
            bucket = r.state.value if r.state.value in ("succeeded", "failed") else "other"
            daily[key][bucket] += 1
    return {
        "version": __version__,
        "state_dir": str(config.state_dir),
        "config_file": str(config_path()) if config_path().is_file() else None,
        "default_provider": config.provider,
        "free_only": config.free_only,
        "storage": config.storage,
        "total_jobs": len(records),
        "running": by_state.get("running", 0) + by_state.get("pending", 0) + by_state.get("submitting", 0),
        "by_state": by_state,
        "by_provider": by_provider,
        "list_price_usd_30d": spend,
        "daily": [{"date": d, **v} for d, v in daily.items()],
    }


def config_dict(config: Config | None = None) -> dict[str, Any]:
    """The effective configuration. Provider options whose names suggest credentials are masked."""
    data = (config or get_config()).model_dump(mode="json")
    for options in data.get("providers", {}).values():
        for key in options:
            if any(word in key.lower() for word in ("token", "secret", "key", "password")):
                options[key] = "***"
    for key in list(data.get("storage_options", {})):
        if any(word in key.lower() for word in ("token", "secret", "key", "password")):
            data["storage_options"][key] = "***"
    return data

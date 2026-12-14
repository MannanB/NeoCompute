"""Job history: listing, refreshing, logs, cancelling and cleaning up."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from neocompute.admin._common import iso, store_of
from neocompute.admin.spending import ACTIVE, paid_by, run_time
from neocompute.config import Config, get_config
from neocompute.core.job import JobState
from neocompute.core.state import JobRecord
from neocompute.engine import detached
from neocompute.engine.refresh import refresh_job
from neocompute.engine.refresh import refresh_unfinished as engine_refresh
from neocompute.errors import JobNotFoundError, UnsupportedCapabilityError
from neocompute.providers import get_provider
from neocompute.runtime import serialization
from neocompute.runtime.worker import RESULT_FILE

log = logging.getLogger("neocompute.admin")


def job_dict(record: JobRecord) -> dict[str, Any]:
    offer = record.offer
    gpu = offer.gpu if offer else None
    now = datetime.now(timezone.utc)
    end = record.finished_at or (None if not record.state.is_terminal else record.updated_at)
    run_seconds = run_time(record, now)
    duration = record.runtime_seconds
    if duration is None:
        duration = run_seconds if record.state in ACTIVE else ((end or now) - record.created_at).total_seconds()
    queued = None
    if record.state in (JobState.SUBMITTING, JobState.PENDING):
        queued = (now - record.created_at).total_seconds()
    return {
        "job_id": record.job_id,
        "call_id": record.call_id or record.job_id,
        "attempt": record.attempt,
        "function": record.function,
        "provider": record.provider,
        "offer": offer.name if offer else None,
        "spot": bool(offer and offer.spot),
        "gpu": f"{gpu.count}x {gpu.type}" if gpu else None,
        "price_per_hour": record.price,
        "run": record.started_by,
        "state": record.state.value,
        "failure": record.failure.value if record.failure else None,
        "exit_code": record.exit_code,
        "message": record.message,
        "quota": record.quota_name,
        "paid_by": paid_by(record),
        "consumed": record.consumed,
        "reserved": record.reserved if not record.state.is_terminal else 0.0,
        "timeout": record.timeout,
        "duration_seconds": duration,
        "queued_seconds": queued,
        "cost_usd": None if record.price is None else record.price * run_seconds / 3600,
        "created_at": iso(record.created_at),
        "updated_at": iso(record.updated_at),
        "started_at": iso(record.started_at),
        "finished_at": iso(record.finished_at),
    }


def find_job(identifier: str, config: Config | None = None) -> JobRecord:
    """A job by job id, or the latest attempt of a call by call id."""
    store = store_of(config)
    if identifier.startswith("call-"):
        attempts = store.call_jobs(identifier)
        if not attempts:
            raise JobNotFoundError(identifier)
        return next((r for r in reversed(attempts) if r.handle is not None), attempts[-1])
    return store.get_job(identifier)


async def refresh_unfinished(config: Config | None = None, limit: int = 50) -> int:
    """Bring unfinished jobs and detached runs up to date; returns how many jobs changed."""
    config = config or get_config()
    await detached.sync(config)
    return await engine_refresh(config, limit)


def list_jobs(
    *,
    state: str | None = None,
    provider: str | None = None,
    function: str | None = None,
    limit: int = 100,
    config: Config | None = None,
) -> list[dict[str, Any]]:
    records = store_of(config).list_jobs(
        state=JobState(state) if state else None, provider=provider, function=function, limit=limit
    )
    return [job_dict(r) for r in records]


async def job_detail(identifier: str, config: Config | None = None) -> dict[str, Any]:
    await detached.sync(config)
    record = await refresh_job(find_job(identifier, config), config)
    detail = job_dict(record)
    detail["started"] = [job_dict(r) for r in store_of(config).jobs_started_by(record.call_id or record.job_id)]
    detail["attempts"] = [job_dict(r) for r in store_of(config).call_jobs(record.call_id or record.job_id)]
    detail["handle"] = record.handle.model_dump(mode="json") if record.handle else None
    detail["error"] = await _remote_error(record, config) if record.state is JobState.FAILED else None
    return detail


async def _remote_error(record: JobRecord, config: Config | None) -> dict[str, Any] | None:
    """The failure the worker recorded in ``result.pkl``: type, message and traceback, if any.

    Only the outer result dict is unpickled; it holds strings, and the
    exception object itself stays as bytes.
    """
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
    detached.check_not_owned(record)
    run = detached.get_run(record.call_id or record.job_id, config)
    if run is not None and not run.done:
        await detached.cancel(run, config)
    provider = get_provider(record.provider, config)
    await provider.cancel(record.handle)
    store_of(config).update_status(record.job_id, await provider.status(record.handle))
    return job_dict(store_of(config).get_job(record.job_id))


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
    store = store_of(config)
    if identifier:
        records = [find_job(identifier, config)]
        detached.check_not_owned(records[0])
    else:
        cutoff = datetime.now(timezone.utc) - older_than
        records = [r for r in store.list_jobs(limit=100_000) if r.state.is_terminal and r.driver is None and r.updated_at < cutoff]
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

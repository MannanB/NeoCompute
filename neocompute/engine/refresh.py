"""Asking providers how unfinished jobs are doing, and recording the answer."""

from __future__ import annotations

import asyncio
import logging

from neocompute.config import Config, get_config
from neocompute.core.state import JobRecord, get_store
from neocompute.providers import get_provider

log = logging.getLogger("neocompute")


async def refresh_job(record: JobRecord, config: Config | None = None) -> JobRecord:
    """Ask the provider for the job's state and record it. Errors leave the record as it was.

    Jobs of a detached run are left to it: two clients must not both act on one job."""
    config = config or get_config()
    if record.state.is_terminal or record.handle is None or record.driver is not None:
        return record
    store = get_store(config.state_dir)
    try:
        status = await get_provider(record.provider, config).status(record.handle)
    except (Exception, SystemExit) as exc:  # some provider SDKs call exit() on bad credentials
        log.debug("Could not refresh %s: %s", record.job_id, exc)
        return record
    if status.state != record.state or status.state.is_terminal:
        store.update_status(record.job_id, status)
        return store.get_job(record.job_id)
    return record


async def refresh_unfinished(config: Config | None = None, limit: int = 50) -> int:
    """Refresh unfinished jobs (at most ``limit``, oldest first); returns how many changed."""
    config = config or get_config()
    records = [r for r in get_store(config.state_dir).all_unfinished() if r.driver is None][:limit]
    updated = await asyncio.gather(*(refresh_job(r, config) for r in records))
    return sum(1 for old, new in zip(records, updated) if old.state != new.state)

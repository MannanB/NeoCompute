"""Shared by the admin modules."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from neocompute.config import Config, get_config
from neocompute.core.state import StateStore, get_store

PROVIDER_TIMEOUT = 45.0
"""Seconds one provider's offers, credits or billing may take before it is reported as not answering,
so that one slow API never holds up a whole overview."""


async def timed(awaitable: Any, what: str) -> Any:
    try:
        return await asyncio.wait_for(awaitable, PROVIDER_TIMEOUT)
    except asyncio.TimeoutError:
        raise TimeoutError(f"{what} did not answer within {PROVIDER_TIMEOUT:g}s") from None


def store_of(config: Config | None = None) -> StateStore:
    return get_store((config or get_config()).state_dir)


def iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None

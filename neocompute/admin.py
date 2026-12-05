"""Operations behind the command line and the dashboard.

Everything here returns plain, JSON-ready dicts and lists, and works from a
fresh process: jobs come from the SQLite store and providers are rebuilt
from the configuration.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from neocompute import __version__
from neocompute.config import Config, config_path, get_config
from neocompute.core.job import JobState
from neocompute.core.state import JobRecord, StateStore, get_store
from neocompute.errors import JobNotFoundError, UnsupportedCapabilityError
from neocompute.providers import AUTO, auto_provider_names, available_providers, get_provider, provider_availability

log = logging.getLogger("neocompute.admin")

PROVIDER_TIMEOUT = 45.0
"""Seconds one provider's offers, quotas or billing may take before it is reported as not answering,
so that one slow API never holds up a whole overview."""


async def _timed(awaitable: Any, what: str) -> Any:
    try:
        return await asyncio.wait_for(awaitable, PROVIDER_TIMEOUT)
    except asyncio.TimeoutError:
        raise TimeoutError(f"{what} did not answer within {PROVIDER_TIMEOUT:g}s") from None


def _store(config: Config | None = None) -> StateStore:
    return get_store((config or get_config()).state_dir)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def job_dict(record: JobRecord) -> dict[str, Any]:
    offer = record.offer
    gpu = offer.gpu if offer else None
    now = datetime.now(timezone.utc)
    end = record.finished_at or (None if not record.state.is_terminal else record.updated_at)
    run_seconds = _run_seconds(record, now)
    duration = record.runtime_seconds
    if duration is None:
        duration = run_seconds if record.state in _ACTIVE else ((end or now) - record.created_at).total_seconds()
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
        "queued_seconds": queued,
        "cost_usd": _job_cost(record, run_seconds / 3600),
        "created_at": _iso(record.created_at),
        "updated_at": _iso(record.updated_at),
        "started_at": _iso(record.started_at),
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
    except (Exception, SystemExit) as exc:  # some provider SDKs call exit() on bad credentials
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
                offers = await _timed(provider.offers(), f"{name} offers")
                entry["offers"] = [o.model_dump(mode="json") for o in offers]
            entry["available"] = True
        except Exception as exc:
            entry["reason"] = f"{type(exc).__name__}: {exc}"
        return entry

    return list(await asyncio.gather(*(one(n) for n in available_providers())))


async def quotas_overview(config: Config | None = None) -> list[dict[str, Any]]:
    from neocompute.core.scheduler import Scheduler

    config = config or get_config()
    statuses = await Scheduler(config).quotas(AUTO)
    periods: dict[tuple[str, str], str] = {}
    for name in {s.provider for s in statuses}:
        try:
            periods.update({(name, p.name): p.period for p in get_provider(name, config).quota_policies()})
        except Exception:  # display only
            pass
    return [
        {**s.model_dump(mode="json"), "remaining": s.remaining, "period": periods.get((s.provider, s.name))}
        for s in statuses
    ]


_ACTIVE = (JobState.SUBMITTING, JobState.PENDING, JobState.RUNNING)


def _run_seconds(record: JobRecord, now: datetime) -> float:
    """Seconds the job has actually run: its recorded runtime once finished; while running, since it
    was first seen running; nothing while it waits in a provider's queue."""
    if record.runtime_seconds is not None:
        return record.runtime_seconds
    if record.state is JobState.RUNNING:
        return max(0.0, (now - (record.started_at or record.created_at)).total_seconds())
    return 0.0


def _job_hours(record: JobRecord, now: datetime) -> float:
    return _run_seconds(record, now) / 3600


def _range_start(days: float, now: datetime) -> datetime:
    """Midnight UTC that starts the last ``days`` calendar days, today included (as ``summary`` buckets them)."""
    first = (now - timedelta(days=max(1, math.ceil(days)) - 1)).date()
    return datetime(first.year, first.month, first.day, tzinfo=timezone.utc)


async def usage_overview(days: float = 30, config: Config | None = None) -> dict[str, Any]:
    """Usage per provider over the last ``days`` calendar days (UTC, today included): every connected
    provider, and any other that ran jobs then.

    Hours and cost come from the job history (cost at list price). ``paid_usd`` is the part
    of that cost that drew on no free allowance or credit. Each provider's allowances
    (``quotas``) cover their own period (weekly, monthly, ...), shown with each one.
    """
    from neocompute.core.quota import QuotaTracker
    from neocompute.core.resources import ResourceSpec

    config = config or get_config()
    store = _store(config)
    now = datetime.now(timezone.utc)
    since = _range_start(days, now)
    records = [r for r in store.list_jobs(limit=100_000) if r.created_at >= since]

    rows: dict[str, dict[str, Any]] = {}

    def row(name: str) -> dict[str, Any]:
        return rows.setdefault(
            name,
            {
                "provider": name,
                "connected": False,
                "reason": None,
                "jobs": 0,
                "running": 0,
                "failed": 0,
                "hours": 0.0,
                "gpu_hours": 0.0,
                "list_usd": 0.0,
                "paid_usd": 0.0,
                "unknown_cost_jobs": 0,
                "quotas": [],
                "quota_error": None,
                "billing": None,
            },
        )

    names = available_providers()
    for name in names:
        reason = provider_availability(name, config)
        entry = row(name)
        entry["connected"], entry["reason"] = reason is None, reason

    for r in records:
        entry = row(r.provider)
        hours = _job_hours(r, now)
        entry["jobs"] += 1
        entry["running"] += r.state in _ACTIVE
        entry["failed"] += r.state is JobState.FAILED
        entry["hours"] += hours
        if r.offer is not None and r.offer.gpu is not None:
            entry["gpu_hours"] += hours * r.offer.gpu.count
        hourly = r.offer.hourly_cost(ResourceSpec()) if r.offer is not None else None
        if hourly is None:
            entry["unknown_cost_jobs"] += 1 if r.offer is not None else 0
            continue
        cost = hourly * hours
        entry["list_usd"] += cost
        if not r.quota_name:
            entry["paid_usd"] += cost

    tracker = QuotaTracker(store)
    for name, entry in rows.items():
        if not entry["connected"]:
            continue
        try:
            provider = get_provider(name, config)
            statuses = await _timed(tracker.status(provider), f"{name} allowances")
            periods = {p.name: p.period for p in provider.quota_policies()}
        except Exception as exc:  # one provider's billing API must not hide the others
            entry["quota_error"] = f"{type(exc).__name__}: {exc}"
            continue
        entry["quotas"] = [
            {**q.model_dump(mode="json"), "remaining": q.remaining, "period": periods.get(q.name)} for q in statuses
        ]
        try:
            entry["billing"] = await _timed(provider.billing(), f"{name} billing")
        except Exception as exc:  # display only: a billing API error hides just this line
            log.warning("Could not read %s billing: %s", name, exc)

    order = {name: i for i, name in enumerate(names)}
    shown = [e for e in rows.values() if e["connected"] or e["jobs"]]
    shown.sort(key=lambda e: (not e["connected"], -e["list_usd"], -e["jobs"], order.get(e["provider"], len(order))))
    totals = {k: sum(e[k] for e in shown) for k in ("jobs", "running", "failed", "hours", "gpu_hours", "list_usd", "paid_usd")}
    return {"days": days, "since": since.isoformat(), "providers": shown, "totals": totals}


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


# Prices


async def offer_catalog(config: Config | None = None) -> dict[str, Any]:
    """Every offer of every provider usable here, with each provider's free allowances.

    Unlike ``providers_overview``, this asks every ready provider, not only those in
    ``auto_providers``, so prices can be compared across all of them. Providers that are
    not usable here are listed with the reason, since their prices cannot be read.
    """
    from neocompute.core.quota import QuotaTracker

    config = config or get_config()
    auto = auto_provider_names(config)
    tracker = QuotaTracker(_store(config))

    async def one(name: str) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": name,
            "ready": False,
            "in_auto": name in auto,
            "reason": provider_availability(name, config),
            "error": None,
            "offers": [],
            "quotas": [],
            "max_concurrency": None,
        }
        if entry["reason"] is not None:
            return entry
        try:
            provider = get_provider(name, config)
            offers = await _timed(provider.offers(), f"{name} offers")
            entry["max_concurrency"] = provider.capabilities().max_concurrency
        except (Exception, SystemExit) as exc:  # one provider's API must not hide the others
            entry["error"] = f"{type(exc).__name__}: {exc}"
            return entry
        entry["ready"] = True
        entry["offers"] = [o.model_dump(mode="json") for o in offers]
        try:
            statuses = await _timed(tracker.status(provider), f"{name} allowances")
            policies = {p.name: p for p in provider.quota_policies()}
            entry["quotas"] = [
                {
                    **q.model_dump(mode="json"),
                    "remaining": q.remaining,
                    "hard": policies[q.name].hard if q.name in policies else False,
                }
                for q in statuses
            ]
        except (Exception, SystemExit) as exc:
            log.warning("Could not read %s allowances: %s", name, exc)
        return entry

    providers = list(await asyncio.gather(*(one(n) for n in available_providers())))
    return {"fetched_at": datetime.now(timezone.utc).isoformat(), "free_only": config.free_only, "providers": providers}


def compare_prices(
    catalog: dict[str, Any],
    *,
    gpu: str | None = None,
    gpu_count: int | None = None,
    cpu: float | None = None,
    memory: float | None = None,
    hours: float = 1.0,
    include_unavailable: bool = False,
) -> dict[str, Any]:
    """Rank the offers in ``catalog`` (see ``offer_catalog``) for one kind of hardware, cheapest first.

    ``gpu`` is a GPU model (``"A100"``; any memory variant matches) or ``None``/``"cpu"`` for
    CPU-only offers. ``gpu_count`` keeps offers with exactly that many GPUs. ``cpu`` and
    ``memory`` are minimums, and also what usage-billed offers are priced for.

    Each row has the list price per hour, per GPU-hour, the list cost of ``hours``, and what
    it would cost you after free allowances (``your_usd``): an allowance covers hours until
    it runs out, then list price applies (or, for a hard allowance such as Colab units, the
    job can't run past it). Rows have ``tier`` ``free``, ``free quota``, ``credits``,
    ``paid`` or ``unknown``, as the scheduler ranks them.

    Also returns ``choices``: the GPU models (and CPU) on offer, to pick from.
    """
    from neocompute.core.resources import GPU, ComputeOffer, ResourceSpec, gpu_family

    family = None if gpu in (None, "", "cpu", "CPU") else gpu_family(gpu)
    spec = ResourceSpec(
        gpu=GPU(count=gpu_count or 1) if family else None,
        cpu=cpu,
        memory_gb=memory,
    )
    hours = max(0.0, float(hours))

    choices: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for p in catalog["providers"]:
        quotas = {q["name"]: q for q in p["quotas"]}
        for raw in p["offers"]:
            offer = ComputeOffer.model_validate(raw)
            fam = gpu_family(offer.gpu.type) if offer.gpu else "cpu"
            choice = choices.setdefault(fam, {"family": fam, "offers": 0, "providers": set(), "counts": set(), "min_per_gpu_hour": None})  # per hour for cpu
            choice["offers"] += 1
            choice["providers"].add(p["name"])
            if offer.gpu:
                choice["counts"].add(offer.gpu.count)
                list_hourly = offer.hourly_cost(ResourceSpec())
                if list_hourly is not None and offer.available:
                    per = list_hourly / offer.gpu.count
                    best = choice["min_per_gpu_hour"]
                    choice["min_per_gpu_hour"] = per if best is None else min(best, per)
            elif offer.available and offer.hourly_cost(ResourceSpec()) is not None:
                per = offer.hourly_cost(ResourceSpec())
                best = choice["min_per_gpu_hour"]
                choice["min_per_gpu_hour"] = per if best is None else min(best, per)
            if fam != (family or "cpu"):
                continue
            if gpu_count and offer.gpu and offer.gpu.count != gpu_count:
                continue
            reasons = [r for r in offer.mismatches(spec) if not r.startswith(("GPU type", "timeout")) and r != (offer.unavailable_reason or "unavailable")]
            if reasons:
                continue  # too small for the CPU or memory asked for
            hourly = offer.hourly_cost(spec)
            count = offer.gpu.count if offer.gpu else 0
            per_gpu = hourly / count if hourly is not None and count else None

            quota = quotas.get(offer.quota) if offer.quota else None
            covered_hours: float | None = None
            tier = "unknown" if hourly is None else "free" if hourly == 0 and offer.quota is None else "paid"
            blocked: str | None = None if offer.available else (offer.unavailable_reason or "unavailable")
            if quota is not None and not (quota["unit"] == "usd" and hourly is None):
                rate = (1.0 if offer.gpu else 0.0) if quota["unit"] == "gpu_hours" else (hourly or 0.0)
                covered_hours = math.inf if rate == 0 else quota["remaining"] / rate
                if covered_hours > 0:
                    tier = "free quota" if not hourly else "credits"
                elif quota.get("hard") or not hourly:
                    blocked = blocked or f"{quota['name']} is used up"
            list_usd = None if hourly is None else hourly * hours
            if hourly is None:
                your_usd = None
            elif covered_hours is None:
                your_usd = list_usd
            elif quota is not None and (quota.get("hard") or not hourly) and hours > covered_hours:
                your_usd = None  # cannot run that long on the allowance, and cannot pay past it
            else:
                your_usd = hourly * max(0.0, hours - covered_hours)
            rows.append(
                {
                    "provider": p["name"],
                    "offer": offer.name,
                    "family": fam,
                    "gpu": offer.gpu.type if offer.gpu else None,
                    "gpu_count": count,
                    "vram_gb": offer.gpu.vram_gb if offer.gpu else None,
                    "cpu": offer.cpu,
                    "memory_gb": offer.memory_gb,
                    "metered": bool(offer.cpu_price_per_hour or offer.memory_price_per_gb_hour),
                    "hourly_usd": hourly,
                    "per_gpu_hour_usd": per_gpu,
                    "list_usd": list_usd,
                    "your_usd": your_usd,
                    "tier": tier,
                    "quota": offer.quota,
                    "quota_unit": quota["unit"] if quota else None,
                    "quota_remaining": quota["remaining"] if quota else None,
                    "covered_hours": None if covered_hours in (None, math.inf) else covered_hours,
                    "max_timeout": offer.max_timeout,
                    "cloud": offer.cloud,
                    "stock": offer.stock,
                    "available": blocked is None,
                    "unavailable_reason": blocked,
                    "in_auto": p["in_auto"],
                    "free_only_blocks": catalog.get("free_only", False) and tier in ("paid", "unknown"),
                }
            )
    if not include_unavailable:
        rows = [r for r in rows if r["available"]]
    rows.sort(key=lambda r: (r["hourly_usd"] is None, r["hourly_usd"] if r["hourly_usd"] is not None else 0, -(r["vram_gb"] or 0), r["provider"]))

    def choice_key(c: dict[str, Any]) -> tuple[int, int, str]:
        known = c["family"] in GPU_ORDER
        return (c["family"] != "cpu", GPU_ORDER.index(c["family"]) if known else len(GPU_ORDER), c["family"])

    listed = sorted(choices.values(), key=choice_key)
    for c in listed:
        c["providers"] = sorted(c["providers"])
        c["counts"] = sorted(c["counts"])
    missing = [
        {"name": p["name"], "reason": p["reason"] or p["error"]}
        for p in catalog["providers"]
        if not p["ready"]
    ]
    return {
        "fetched_at": catalog["fetched_at"],
        "query": {"gpu": family or "cpu", "gpu_count": gpu_count, "cpu": cpu, "memory": memory, "hours": hours},
        "choices": listed,
        "rows": rows,
        "providers_compared": [p["name"] for p in catalog["providers"] if p["ready"]],
        "providers_missing": missing,
        "free_only": catalog.get("free_only", False),
    }


GPU_ORDER = ["T4", "RTX 2000", "RTX 3070", "RTX 3080", "A4000", "RTX 4000", "L4", "A4500", "RTX 3090", "A10", "A5000", "V100", "P100",
             "RTX 4070", "RTX 4080", "A40", "A6000", "RTX 4090", "RTX 5080", "RTX 5090", "L40", "L40S", "RTX 6000", "RTX PRO 6000",
             "A100", "H100", "H200", "B200", "B300", "MI300X", "P4", "K80"]  # fmt: skip
"""Rough price order for listing GPU models, cheapest first."""


def volumes_overview() -> list[dict[str, Any]]:
    from neocompute.api.volume import list_volumes

    return [v.model_dump(mode="json") for v in list_volumes()]


# Summary


def _job_cost(record: JobRecord, hours: float) -> float | None:
    from neocompute.core.resources import ResourceSpec

    if record.offer is None:
        return None
    hourly = record.offer.hourly_cost(ResourceSpec())
    return None if hourly is None else hourly * hours


def summary(days: int = 14, config: Config | None = None) -> dict[str, Any]:
    """Counts, hours and spend over the last ``days`` (and the last 30), and per-day buckets for ``days``.

    Spend is at list price, before free allowances and credits.
    """
    config = config or get_config()
    days = int(min(max(days, 1), 366))
    records = _store(config).list_jobs(limit=100_000)
    now = datetime.now(timezone.utc)
    recent = [r for r in records if r.created_at >= now - timedelta(days=30)]
    by_state: dict[str, int] = {}
    for r in recent:
        by_state[r.state.value] = by_state.get(r.state.value, 0) + 1
    by_provider: dict[str, dict[str, float]] = {}
    spend_30d = 0.0
    for r in recent:
        hours = _job_hours(r, now)
        entry = by_provider.setdefault(r.provider, {"jobs": 0, "hours": 0.0, "failed": 0})
        entry["jobs"] += 1
        entry["hours"] += hours
        entry["failed"] += r.state is JobState.FAILED
        spend_30d += _job_cost(r, hours) or 0.0

    first_day = (now - timedelta(days=days - 1)).date()
    daily = {
        (first_day + timedelta(days=i)).isoformat(): {
            "succeeded": 0, "failed": 0, "other": 0, "hours": 0.0, "gpu_hours": 0.0, "cost_usd": 0.0,
        }
        for i in range(days)
    }  # fmt: skip
    window = {"days": days, "jobs": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "active": 0,
              "hours": 0.0, "gpu_hours": 0.0, "list_usd": 0.0, "unknown_cost_jobs": 0}  # fmt: skip
    for r in records:
        key = r.created_at.astimezone(timezone.utc).date().isoformat()
        bucket = daily.get(key)
        if bucket is None:
            continue
        hours = _job_hours(r, now)
        gpu_hours = hours * r.offer.gpu.count if r.offer is not None and r.offer.gpu is not None else 0.0
        cost = _job_cost(r, hours)
        outcome = r.state.value if r.state.value in ("succeeded", "failed") else "other"
        bucket[outcome] += 1
        bucket["hours"] += hours
        bucket["gpu_hours"] += gpu_hours
        bucket["cost_usd"] += cost or 0.0
        window["jobs"] += 1
        window["hours"] += hours
        window["gpu_hours"] += gpu_hours
        window["list_usd"] += cost or 0.0
        window["unknown_cost_jobs"] += cost is None and r.offer is not None
        if r.state in _ACTIVE:
            window["active"] += 1
        elif r.state.value in ("succeeded", "failed", "cancelled"):
            window[r.state.value] += 1
    finished = window["succeeded"] + window["failed"]
    window["success_rate"] = window["succeeded"] / finished if finished else None
    return {
        "version": __version__,
        "state_dir": str(config.state_dir),
        "config_file": str(config_path()) if config_path().is_file() else None,
        "default_provider": config.provider,
        "auto_providers": auto_provider_names(config),
        "free_only": config.free_only,
        "storage": config.storage,
        "home": getattr(config, "home", None),
        "total_jobs": len(records),
        "running": sum(1 for r in records if r.state in _ACTIVE),
        "by_state": by_state,
        "by_provider": by_provider,
        "list_price_usd_30d": spend_30d,
        "window": window,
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

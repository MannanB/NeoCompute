"""What hardware costs, on every provider set up here."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Any

from neocompute.admin._common import store_of, timed
from neocompute.config import Config, get_config
from neocompute.core.quota import QuotaTracker
from neocompute.core.resources import GPU, ComputeOffer, ResourceSpec, gpu_family
from neocompute.providers import auto_provider_names, available_providers, get_provider, provider_availability

log = logging.getLogger("neocompute.admin")


async def offer_catalog(config: Config | None = None) -> dict[str, Any]:
    """Every offer of every provider usable here, with each provider's free credits.

    Unlike ``providers_overview``, this asks every ready provider, not only those in
    ``auto_providers``, so prices can be compared across all of them. Providers that are
    not usable here are listed with the reason, since their prices cannot be read.
    """
    config = config or get_config()
    auto = auto_provider_names(config)
    tracker = QuotaTracker(store_of(config))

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
            offers = await timed(provider.offers(), f"{name} offers")
            entry["max_concurrency"] = provider.capabilities().max_concurrency
        except (Exception, SystemExit) as exc:  # one provider's API must not hide the others
            entry["error"] = f"{type(exc).__name__}: {exc}"
            return entry
        entry["ready"] = True
        entry["offers"] = [o.model_dump(mode="json") for o in offers]
        try:
            statuses = await timed(tracker.status(provider), f"{name} allowances")
            entry["quotas"] = [{**q.model_dump(mode="json"), "remaining": q.remaining} for q in statuses]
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
    it would cost you after free credits (``your_usd``): a credit covers hours until it
    runs out, then list price applies. Where money can't buy more (Kaggle's GPU hours, Colab's
    compute units), ``your_usd`` is ``None`` past the ``covered_hours`` that are left. Rows have ``tier`` ``free``, ``credits``, ``paid``
    or ``unknown``, as the scheduler ranks them. Spot offers have ``spot`` set, and in
    ``spot_saves`` the fraction saved over the same hardware on demand.

    Also returns ``choices``: the GPU models (and CPU) on offer, to pick from.
    """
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
        on_demand = {o["name"]: o["price_per_hour"] for o in p["offers"] if not o.get("spot")}
        for raw in p["offers"]:
            offer = ComputeOffer.model_validate(raw)
            fam = gpu_family(offer.gpu.type) if offer.gpu else "cpu"
            choice = choices.setdefault(fam, {"family": fam, "offers": 0, "providers": set(), "counts": set(), "min_per_gpu_hour": None, "min_spot_per_gpu_hour": None})  # per hour for cpu
            low = "min_spot_per_gpu_hour" if offer.spot else "min_per_gpu_hour"
            choice["offers"] += 1
            choice["providers"].add(p["name"])
            if offer.gpu:
                choice["counts"].add(offer.gpu.count)
                list_hourly = offer.hourly_cost(ResourceSpec())
                if list_hourly is not None and offer.available:
                    per = list_hourly / offer.gpu.count
                    best = choice[low]
                    choice[low] = per if best is None else min(best, per)
            elif offer.available and offer.hourly_cost(ResourceSpec()) is not None:
                per = offer.hourly_cost(ResourceSpec())
                best = choice[low]
                choice[low] = per if best is None else min(best, per)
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
            tier = "unknown" if hourly is None else "free" if hourly == 0 else "paid"
            blocked: str | None = None if offer.available else (offer.unavailable_reason or "unavailable")
            if quota is not None and hourly:
                covered_hours = quota["remaining"] / hourly
                if covered_hours > 0:
                    tier = "credits"
            list_usd = None if hourly is None else hourly * hours
            your_usd = None if hourly is None else hourly * max(0.0, hours - (covered_hours or 0.0))
            if offer.max_timeout_reason and offer.max_timeout is not None:  # an allowance money can't extend
                covered_hours = min(offer.max_timeout / 3600, math.inf if covered_hours is None else covered_hours)
                if hours > covered_hours:
                    your_usd = None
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
                    "quota_remaining": quota["remaining"] if quota else None,
                    "covered_hours": covered_hours,
                    "max_timeout": offer.max_timeout,
                    "spot": offer.spot,
                    "spot_saves": 1 - offer.price_per_hour / on_demand[offer.base_name]
                    if offer.spot and offer.price_per_hour is not None and on_demand.get(offer.base_name)
                    else None,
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

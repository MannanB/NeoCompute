"""Choosing where a workload runs, and submitting it there.

Candidates are offers that meet the resource requirements (any of a job's GPU
choices: ``gpu=["H100", "A100"]``), ranked by tier:

0. free: costs nothing (your machine, or one you reach over SSH);
1. credits: list price, covered by a free credit (e.g. Modal's monthly credit);
2. paid: costs money, or the cost is unknown. Never used when ``free_only`` is on.

A credit must have room for the job's full timeout. Within a tier, an earlier
GPU choice comes first, then the smallest hardware that fits comes first, then the cheapest, then the
configured provider order.

Within a tier, among offers with the same GPUs, a provider that already
keeps the workload's source-volume builds comes before one that would build
them again.

Spot offers are candidates only when the job allows them (``ResourceSpec.spot``).
They compete on price like any other; one that was taken back in the last hour
(from any call) is ranked as if it cost 50% more for each time, so a market that
keeps reclaiming machines loses to the next cheapest.

A remote provider that cannot reach the home is never a candidate
(``jobcontext.storage_reach``): every job it ran would lose its checkpoints
and writable volumes.

If submission fails or the provider rejects the workload, the next
candidate is tried. When the only candidates are at their concurrency
limit, submission waits for a slot.

``exclude`` lists (provider, offer) pairs that already failed this call;
failover uses it to move a call elsewhere.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from neocompute.config import Config, get_config
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus, new_job_id
from neocompute.core.quota import QuotaPolicy, QuotaStatus, QuotaTracker
from neocompute.core.resources import ComputeOffer, ResourceSpec
from neocompute.core.state import StateStore, get_store
from neocompute.core.workload import Workload
from neocompute.engine import jobcontext
from neocompute.errors import ConfigError, InfrastructureError, NoEligibleOfferError, UnsupportedCapabilityError
from neocompute.providers import AUTO, auto_provider_names, available_providers, get_provider, provider_availability
from neocompute.providers.base import Provider

log = logging.getLogger("neocompute.scheduler")

TIER_FREE, TIER_CREDITS, TIER_PAID = 0, 1, 2
TIER_NAMES = {TIER_FREE: "free", TIER_CREDITS: "credits", TIER_PAID: "paid"}

PREEMPTION_MEMORY = timedelta(hours=1)
PREEMPTION_PENALTY = 0.5
"""Ranking price of a spot offer rises by this fraction for each recent preemption."""


@dataclass
class Candidate:
    provider: Provider
    offer: ComputeOffer
    tier: int
    hourly_cost: float | None
    priority: int
    quota: QuotaPolicy | None = None
    missing_volumes: int = 0
    """Volumes this provider does not keep yet (and would build), plus writable volumes kept in
    another provider's storage."""
    preemptions: int = 0
    """Times this spot offer was taken back in the last hour."""
    preference: int = 0
    """Which GPU choice of the job the offer meets: 0 for ``gpu``, then its fallbacks in order."""

    @property
    def ranking_cost(self) -> float:
        if self.hourly_cost is None:
            return math.inf
        return self.hourly_cost * (1 + PREEMPTION_PENALTY * self.preemptions)

    def sort_key(self) -> tuple[float, ...]:
        gpu = self.offer.gpu
        return (
            self.tier,
            self.preference,
            gpu.count if gpu else 0,
            round(gpu.vram_gb or 0) if gpu else 0,  # 23.99 and 24 GB are the same card
            self.missing_volumes,
            self.ranking_cost,
            self.priority,
            self.offer.cpu or 0,
        )

    def describe(self) -> str:
        cost = "unknown cost" if self.hourly_cost is None else f"${self.hourly_cost:.3f}/h"
        taken = f", taken back {self.preemptions}x in the last hour" if self.preemptions else ""
        return f"{self.provider.name}/{self.offer.name} ({TIER_NAMES[self.tier]}, {cost}{taken})"


@dataclass
class Plan:
    candidates: list[Candidate] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    busy: list[str] = field(default_factory=list)
    quotas: list[QuotaStatus] = field(default_factory=list)

    def explain(self) -> str:
        lines = [*self.rejected, *(f"{b}: at concurrency limit" for b in self.busy)]
        return "\n  ".join(lines) or "no providers returned offers"


def _quota_reason(policy: QuotaPolicy, status: QuotaStatus, need: float) -> str:
    resets = f", resets {status.resets_at:%Y-%m-%d %H:%M} UTC" if status.resets_at else ""
    return f"{policy.name}: job may need ${need:.2f} of credit but ${status.remaining:.2f} left{resets}"


def _expiry_reason(policy: QuotaPolicy, timeout: int) -> str | None:
    """Why a job with ``timeout`` could outlive the allowance, or ``None``."""
    if policy.expires_at is None:
        return None
    now = datetime.now(timezone.utc)
    if now >= policy.expires_at:
        return f"{policy.name} expired {policy.expires_at:%Y-%m-%d %H:%M} UTC"
    if now + timedelta(seconds=timeout) > policy.expires_at:
        return f"{policy.name} expires {policy.expires_at:%Y-%m-%d %H:%M} UTC, before this job's timeout would end"
    return None


class Scheduler:
    def __init__(self, config: Config | None = None) -> None:
        self.config = config or get_config()
        self.store: StateStore = get_store(self.config.state_dir)
        self.quota = QuotaTracker(self.store)

    def provider_names(self, provider: str | None) -> list[str]:
        name = provider or self.config.provider
        if name == AUTO:
            return auto_provider_names(self.config)
        if name not in available_providers():
            raise ConfigError(f"Unknown provider {name!r}. Available: {', '.join(available_providers())}")
        return [name]

    async def plan(
        self,
        spec: ResourceSpec,
        provider: str | None = None,
        exclude: Collection[tuple[str, str]] = (),
        volumes: Collection[str] = (),
        owners: Collection[str] = (),
    ) -> Plan:
        """Rank offers for ``spec``. ``volumes`` are registry keys (see ``jobcontext.volume_keys``);
        ``owners`` name the provider of each writable volume kept in a provider's storage."""
        names = self.provider_names(provider)
        plan = Plan()
        excluded = set(exclude)
        results = await asyncio.gather(
            *(self._provider_candidates(name, i, spec, plan, excluded) for i, name in enumerate(names))
        )
        copies = self.store.volume_copies(list(volumes))
        preempted = self.store.recent_preemptions(datetime.now(timezone.utc) - PREEMPTION_MEMORY)
        for group in results:
            for candidate in group:
                candidate.preemptions = preempted.get((candidate.provider.name, candidate.offer.name), 0)
                candidate.missing_volumes = sum(candidate.provider.name not in copies.get(k, ()) for k in volumes)
                candidate.missing_volumes += sum(candidate.provider.name != owner for owner in owners)
            plan.candidates.extend(group)
        plan.candidates.sort(key=Candidate.sort_key)
        return plan

    async def _provider_candidates(
        self, name: str, priority: int, spec: ResourceSpec, plan: Plan, exclude: set[tuple[str, str]]
    ) -> list[Candidate]:
        reason = provider_availability(name, self.config)
        if reason is not None:
            plan.rejected.append(f"{name}: {reason}")
            return []
        try:
            provider = get_provider(name, self.config)
            problem = jobcontext.storage_reach(provider, jobcontext.home_storage(self.config))
            if problem is not None:
                plan.rejected.append(f"{name}: {problem}")
                return []
            offers = await provider.offers()
            statuses = {s.name: s for s in await self.quota.status(provider)}
        except Exception as exc:
            plan.rejected.append(f"{name}: unavailable ({type(exc).__name__}: {exc})")
            return []
        plan.quotas.extend(statuses.values())
        policies = {p.name: p for p in provider.quota_policies()}
        limit = provider.capabilities().max_concurrency
        busy = limit is not None and self.store.active_count(name) >= limit
        if busy:  # job states only change when polled: refresh before declaring the provider full
            await self._refresh_unfinished(provider)
            busy = self.store.active_count(name) >= limit

        spot = self.config.spot if spec.spot is None else spec.spot
        spot_skipped = 0
        found: list[Candidate] = []
        for offer in offers:
            label = f"{name}/{offer.name}"
            if (name, offer.name) in exclude:
                plan.rejected.append(f"{label}: already failed this call")
                continue
            preference, mismatches = offer.fit(spec)
            if mismatches:
                if spot or not offer.spot:
                    plan.rejected.append(f"{label}: {'; '.join(mismatches)}")
                continue
            if offer.spot and not spot:
                spot_skipped += 1
                continue
            hourly = offer.hourly_cost(spec)
            if spot == "only" and not offer.spot and hourly != 0:  # free hardware is always welcome
                plan.rejected.append(f"{label}: on-demand (spot is \"only\")")
                continue
            candidate = Candidate(provider, offer, TIER_FREE if hourly == 0 else TIER_PAID, hourly, priority, preference=preference)
            paid_reason = "cost unknown" if hourly is None else f"costs ${hourly:.3f}/h"
            policy = policies.get(offer.quota) if offer.quota and hourly else None
            if policy is not None and hourly is not None:
                status = statuses[policy.name]
                need = hourly * spec.timeout / 3600
                expiry = _expiry_reason(policy, spec.timeout)
                if expiry is not None:
                    plan.rejected.append(f"{label}: {expiry}")
                    continue
                if need <= status.remaining:
                    candidate.tier, candidate.quota = TIER_CREDITS, policy
                else:
                    paid_reason = f"{paid_reason}, beyond free credit ({_quota_reason(policy, status, need)})"
            if candidate.tier == TIER_PAID and self.config.free_only:
                plan.rejected.append(f"{label}: {paid_reason} (free_only is on)")
                continue
            found.append(candidate)
        if spot_skipped:
            plan.rejected.append(f"{name}: {spot_skipped} spot offer(s) fit, but the job does not allow spot (spot=True)")
        if found and busy:
            plan.busy.append(name)
            return []
        return found

    async def _refresh_unfinished(self, provider: Provider) -> None:
        for record in self.store.unfinished_jobs(provider.name):
            if record.handle is None or record.driver is not None:  # a detached run looks after its own
                continue
            try:
                status = await provider.status(record.handle)
            except Exception as exc:
                log.debug("Could not refresh %s: %s", record.job_id, exc)
                continue
            if status.state.is_terminal:
                self.store.update_status(record.job_id, status)

    async def submit(
        self,
        workload: Workload,
        *,
        provider: str | None = None,
        call_id: str | None = None,
        attempt: int = 1,
        exclude: Collection[tuple[str, str]] = (),
    ) -> tuple[Provider, JobHandle]:
        """Submit ``workload`` to the best candidate. ``call_id`` groups the attempts of one call."""
        waited = False
        keys = jobcontext.volume_keys(workload)
        owners = jobcontext.volume_owners(workload)
        while True:
            plan = await self.plan(workload.resources, provider, exclude, keys, owners)
            if plan.candidates or not plan.busy:
                break  # a candidate, or nothing will free up (fail below)
            if not waited:
                log.info("Waiting to submit %s: all eligible providers are at their concurrency limit", workload.name)
                waited = True
            await asyncio.sleep(self.config.poll_interval)
        if not plan.candidates:
            raise NoEligibleOfferError(f"No eligible offer for {workload.name}:\n  {plan.explain()}")

        unsupported: dict[str, str] = {}
        failures: list[str] = []
        for candidate in plan.candidates:
            name = candidate.provider.name
            if name in unsupported:
                continue
            job_id = new_job_id()
            try:
                attached = await jobcontext.attach(
                    workload,
                    provider=candidate.provider,
                    config=self.config,
                    call_id=call_id or job_id,
                    job_id=job_id,
                    attempt=attempt,
                )
                candidate.provider.validate(attached)
            except UnsupportedCapabilityError as exc:
                unsupported[name] = str(exc)
                continue
            self.store.create_job(
                job_id,
                provider=name,
                function=workload.name,
                offer=candidate.offer,
                timeout=workload.resources.timeout,
                quota_name=candidate.quota.name if candidate.quota else None,
                quota_rate=(candidate.hourly_cost or 0.0) if candidate.quota else 0.0,
                hourly_usd=candidate.hourly_cost,
                call_id=call_id,
                attempt=attempt,
            )
            try:
                handle = await candidate.provider.submit(attached, job_id, candidate.offer)
            except Exception as exc:
                message = f"submission to {candidate.describe()} failed: {type(exc).__name__}: {exc}"
                self.store.update_status(
                    job_id, JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message=message)
                )
                log.warning("%s; trying the next candidate", message)
                failures.append(message)
                continue
            except BaseException:
                self.store.update_status(
                    job_id, JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message="submission interrupted")
                )
                raise
            self.store.mark_submitted(job_id, handle)
            log.info("Submitted %s as %s on %s (attempt %d)", workload.name, job_id, candidate.describe(), attempt)
            return candidate.provider, handle

        if failures:
            raise InfrastructureError("Every candidate failed to accept the job:\n  " + "\n  ".join(failures))
        raise UnsupportedCapabilityError("\n".join(unsupported.values()))

    async def quotas(self, provider: str | None = None) -> list[QuotaStatus]:
        statuses: list[QuotaStatus] = []
        for name in self.provider_names(provider or AUTO):
            if provider_availability(name, self.config) is not None:
                continue
            statuses.extend(await self.quota.status(get_provider(name, self.config)))
        return statuses


def get_scheduler() -> Scheduler:
    return Scheduler(get_config())

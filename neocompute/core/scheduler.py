"""Choosing where a workload runs, and submitting it there.

Candidates are offers that meet the resource requirements, ranked by tier:

0. free: costs nothing, draws on no quota (e.g. local);
1. free quota: costs nothing but uses an allowance (e.g. Kaggle GPU hours);
2. credits: list price, covered by a free credit allowance (e.g. Modal's monthly credit);
3. paid: costs money, or the cost is unknown. Never used when ``free_only`` is on.

An allowance must have room for the job's full timeout. Within a tier,
the smallest hardware that fits comes first, then the cheapest, then the
configured provider order.

If submission fails or the provider rejects the workload, the next
candidate is tried. When the only candidates are at their concurrency
limit, submission waits for a slot. It also waits while another running
job writes one of the workload's writable volumes (one writer at a time).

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
from neocompute.core import jobcontext
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus, new_job_id
from neocompute.core.quota import QuotaPolicy, QuotaStatus, QuotaTracker
from neocompute.core.resources import ComputeOffer, ResourceSpec
from neocompute.core.state import StateStore, get_store
from neocompute.core.workload import Workload
from neocompute.errors import InfrastructureError, NoEligibleOfferError, UnsupportedCapabilityError
from neocompute.providers import AUTO, auto_provider_names, get_provider, provider_availability
from neocompute.providers.base import Provider

log = logging.getLogger("neocompute.scheduler")

TIER_FREE, TIER_QUOTA, TIER_CREDITS, TIER_PAID = 0, 1, 2, 3
TIER_NAMES = {TIER_FREE: "free", TIER_QUOTA: "free quota", TIER_CREDITS: "credits", TIER_PAID: "paid"}


@dataclass
class Candidate:
    provider: Provider
    offer: ComputeOffer
    tier: int
    hourly_cost: float | None
    priority: int
    quota: QuotaPolicy | None = None
    quota_rate: float = 0.0

    def sort_key(self) -> tuple[float, ...]:
        gpu = self.offer.gpu
        return (
            self.tier,
            gpu.count if gpu else 0,
            (gpu.vram_gb or 0) if gpu else 0,
            self.hourly_cost if self.hourly_cost is not None else math.inf,
            self.priority,
            self.offer.cpu or 0,
        )

    def describe(self) -> str:
        cost = "unknown cost" if self.hourly_cost is None else f"${self.hourly_cost:.3f}/h"
        return f"{self.provider.name}/{self.offer.name} ({TIER_NAMES[self.tier]}, {cost})"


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
    unit = "GPU-hours" if policy.unit == "gpu_hours" else "USD of credit"
    resets = f", resets {status.resets_at:%Y-%m-%d %H:%M} UTC" if status.resets_at else ""
    return f"{policy.name}: job may need {need:.2f} {unit} but {status.remaining:.2f} left{resets}"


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
        return auto_provider_names(self.config) if name == AUTO else [name]

    async def plan(
        self, spec: ResourceSpec, provider: str | None = None, exclude: Collection[tuple[str, str]] = ()
    ) -> Plan:
        names = self.provider_names(provider)
        plan = Plan()
        excluded = set(exclude)
        results = await asyncio.gather(
            *(self._provider_candidates(name, i, spec, plan, excluded) for i, name in enumerate(names))
        )
        for group in results:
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

        found: list[Candidate] = []
        for offer in offers:
            label = f"{name}/{offer.name}"
            if (name, offer.name) in exclude:
                plan.rejected.append(f"{label}: already failed this call")
                continue
            mismatches = offer.mismatches(spec)
            if mismatches:
                plan.rejected.append(f"{label}: {'; '.join(mismatches)}")
                continue
            hourly = offer.hourly_cost(spec)
            policy = policies.get(offer.quota) if offer.quota else None
            candidate = Candidate(provider, offer, TIER_PAID, hourly, priority)
            paid_reason = "cost unknown" if hourly is None else f"costs ${hourly:.3f}/h"
            if policy is not None and policy.unit == "usd" and hourly is None:
                policy = None  # an unknown price cannot be checked against a credit balance: paid
            if policy is not None:
                status = statuses[policy.name]
                rate = policy.rate(offer, spec)
                need = rate * spec.timeout / 3600
                expiry = _expiry_reason(policy, spec.timeout)
                if expiry is not None:
                    plan.rejected.append(f"{label}: {expiry}")
                    continue
                if need <= status.remaining:
                    candidate.tier = TIER_QUOTA if not hourly else TIER_CREDITS
                    candidate.quota, candidate.quota_rate = policy, rate
                elif not hourly:
                    plan.rejected.append(f"{label}: {_quota_reason(policy, status, need)}")
                    continue
                else:
                    paid_reason = f"{paid_reason}, beyond free credit ({_quota_reason(policy, status, need)})"
            elif hourly == 0:
                candidate.tier = TIER_FREE
            if candidate.tier == TIER_PAID and self.config.free_only:
                plan.rejected.append(f"{label}: {paid_reason} (free_only is on)")
                continue
            found.append(candidate)
        if found and busy:
            plan.busy.append(name)
            return []
        return found

    async def _refresh_unfinished(self, provider: Provider) -> None:
        for record in self.store.unfinished_jobs(provider.name):
            if record.handle is None:
                continue
            try:
                status = await provider.status(record.handle)
            except Exception as exc:
                log.debug("Could not refresh %s: %s", record.job_id, exc)
                continue
            if status.state.is_terminal:
                self.store.update_status(record.job_id, status)

    async def select(self, spec: ResourceSpec, provider: str | None = None) -> tuple[Provider, ComputeOffer]:
        plan = await self.plan(spec, provider)
        if not plan.candidates:
            raise NoEligibleOfferError(f"No eligible offer:\n  {plan.explain()}")
        best = plan.candidates[0]
        return best.provider, best.offer

    async def _busy_volumes(self, workload: Workload, call_id: str | None) -> list[str]:
        """Writable volumes of ``workload`` that another running job writes."""
        busy: list[str] = []
        for volume in workload.volumes:
            if volume.read_only:
                continue
            writers = [r for r in self.store.volume_writers(volume.name) if r.call_id != call_id]
            if writers:  # states change only when polled: refresh before declaring the volume taken
                for name in {r.provider for r in writers}:
                    try:
                        await self._refresh_unfinished(get_provider(name, self.config))
                    except Exception as exc:
                        log.debug("Could not refresh %s: %s", name, exc)
                writers = [r for r in self.store.volume_writers(volume.name) if r.call_id != call_id]
            if writers:
                busy.append(f"{volume.name} (written by {writers[0].job_id})")
        return busy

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
        while True:
            plan = await self.plan(workload.resources, provider, exclude)
            busy_volumes = await self._busy_volumes(workload, call_id)
            if not plan.candidates and not plan.busy:
                break  # nothing will free up: fail below
            if plan.candidates and not busy_volumes:
                break
            if not waited:
                reason = f"volume {', '.join(busy_volumes)}" if busy_volumes else "all eligible providers are at their concurrency limit"
                log.info("Waiting to submit %s: %s", workload.name, reason)
                waited = True
            await asyncio.sleep(self.config.poll_interval)
        if not plan.candidates:
            raise NoEligibleOfferError(f"No eligible offer for {workload.name}:\n  {plan.explain()}")

        storage = jobcontext.shared_storage(self.config)
        writable = [v.name for v in workload.volumes if not v.read_only]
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
                    storage=storage,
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
                quota_rate=candidate.quota_rate,
                call_id=call_id,
                attempt=attempt,
                writable_volumes=writable,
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

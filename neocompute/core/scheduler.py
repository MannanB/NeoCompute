"""Provider selection and submission.

For now the scheduler uses one provider (the function's, the app's or the
configured default) and checks that it has an eligible offer. Ranking
across providers, quota tracking and failover come later.
"""

from __future__ import annotations

from neocompute.config import Config, get_config
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus, new_job_id
from neocompute.core.resources import ComputeOffer, ResourceSpec
from neocompute.core.state import StateStore, get_store
from neocompute.core.workload import Workload
from neocompute.errors import NoEligibleOfferError
from neocompute.providers import get_provider
from neocompute.providers.base import Provider


def eligible_offers(offers: list[ComputeOffer], spec: ResourceSpec, *, free_only: bool) -> tuple[list[ComputeOffer], list[str]]:
    """Split offers into eligible ones (cheapest first) and rejection reasons."""
    eligible: list[ComputeOffer] = []
    rejected: list[str] = []
    for offer in offers:
        reasons = offer.mismatches(spec)
        if free_only and not offer.is_free:
            if offer.price_per_hour is None:
                reasons.append("cost unknown (free_only is on)")
            else:
                reasons.append(f"costs ${offer.price_per_hour:g}/h (free_only is on)")
        if reasons:
            rejected.append(f"{offer.provider}/{offer.name}: {'; '.join(reasons)}")
        else:
            eligible.append(offer)
    eligible.sort(key=lambda o: (o.price_per_hour is None, o.price_per_hour or 0.0))
    return eligible, rejected


class Scheduler:
    def __init__(self, config: Config | None = None) -> None:
        self.config = config or get_config()
        self.store: StateStore = get_store(self.config.state_dir)

    async def select(self, spec: ResourceSpec, provider: str | None = None) -> tuple[Provider, ComputeOffer]:
        chosen = get_provider(provider or self.config.provider, self.config)
        offers = await chosen.offers()
        eligible, rejected = eligible_offers(offers, spec, free_only=self.config.free_only)
        if not eligible:
            detail = "\n  ".join(rejected) or "provider returned no offers"
            raise NoEligibleOfferError(f"No eligible offer on provider {chosen.name!r}:\n  {detail}")
        return chosen, eligible[0]

    async def submit(self, workload: Workload, *, provider: str | None = None) -> tuple[Provider, JobHandle]:
        chosen, _offer = await self.select(workload.resources, provider)
        chosen.validate(workload)
        job_id = new_job_id()
        self.store.create_job(job_id, provider=chosen.name, function=workload.name)
        try:
            handle = await chosen.submit(workload, job_id)
        except BaseException as exc:
            self.store.update_status(
                job_id,
                JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message=f"submission failed: {exc}"),
            )
            raise
        self.store.mark_submitted(job_id, handle)
        return chosen, handle


def get_scheduler() -> Scheduler:
    return Scheduler(get_config())

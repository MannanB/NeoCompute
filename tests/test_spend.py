"""Where the money went: ``admin.spend`` over a made-up history."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from neocompute import admin
from neocompute.config import get_config
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import ComputeOffer, GPUOffer
from neocompute.core.state import get_store

NOW = datetime.now(timezone.utc)


def add(job_id, provider, hours, *, price, gpu=None, count=1, credit=None, fn="train", call=None, days_ago=0, failure=None):
    """One finished job that ran ``hours`` at ``price`` an hour."""
    store = get_store(get_config().state_dir)
    offer = ComputeOffer(provider=provider, name="x", gpu=GPUOffer(type=gpu, count=count) if gpu else None, price_per_hour=price)
    store.create_job(job_id, provider=provider, function=fn, offer=offer, timeout=86400, call_id=call, hourly_usd=price, quota_name=credit)
    store.mark_submitted(job_id, JobHandle(job_id=job_id, provider=provider, provider_job_id="1", data={}))
    state = JobState.FAILED if failure else JobState.SUCCEEDED
    store.update_status(job_id, JobStatus(state=state, failure=failure, runtime_seconds=hours * 3600))
    store._update(job_id, created_at=(NOW - timedelta(days=days_ago)).isoformat())


def test_who_paid():
    add("job-a", "modal", 2, price=1.0, gpu="A10G", credit="modal_credits")
    add("job-b", "runpod", 3, price=0.5, gpu="RTX 4090", count=2)
    add("job-c", "local", 5, price=0.0)
    add("job-d", "thunder", 1, price=None, gpu="T4")
    totals = admin.spend()["totals"]
    assert totals["jobs"] == 4 and totals["hours"] == pytest.approx(11)
    assert totals["gpu_hours"] == pytest.approx(2 + 3 * 2 + 1)
    assert (totals["usd"], totals["credits_usd"], totals["paid_usd"]) == pytest.approx((3.5, 2.0, 1.5))
    assert totals["unknown_cost_jobs"] == 1  # said out loud, not counted as zero


def test_groups_add_up_and_put_the_expensive_first():
    add("job-a", "modal", 2, price=1.0, gpu="A100-40GB", fn="train")
    add("job-b", "runpod", 1, price=3.0, gpu="NVIDIA A100-SXM4-80GB", fn="eval")
    add("job-c", "modal", 1, price=0.5, fn="train")
    data = admin.spend()
    names = {by: [(r["name"], pytest.approx(r["usd"])) for r in rows] for by, rows in data["groups"].items()}
    assert names == {
        "provider": [("runpod", 3.0), ("modal", 2.5)],
        "function": [("eval", 3.0), ("train", 2.5)],
        "gpu": [("A100", 5.0), ("CPU", 0.5)],  # one model, however each provider spells it
    }
    assert data["daily"][-1]["by_provider"] == pytest.approx({"modal": 2.5, "runpod": 3.0})


def test_a_call_counts_every_attempt():
    add("job-1", "vast", 1, price=0.4, gpu="T4", call="call-1", failure=FailureKind.PREEMPTED, days_ago=0.001)
    add("job-2", "runpod", 2, price=0.5, gpu="T4", call="call-1")
    data = admin.spend()
    (call,) = data["calls"]
    assert call["jobs"] == 2 and call["usd"] == pytest.approx(1.4) and call["state"] == "succeeded"
    assert call["providers"] == ["vast", "runpod"]
    assert data["totals"]["preempted"] == 1 and data["totals"]["success_rate"] == 1.0


def test_range_and_month():
    add("job-new", "modal", 1, price=1.0)
    add("job-old", "modal", 1, price=10.0, days_ago=40)
    assert admin.spend(days=7)["totals"]["usd"] == pytest.approx(1.0)
    assert admin.spend(days=60)["totals"]["usd"] == pytest.approx(11.0)
    assert admin.spend(days=7)["month"]["usd"] == pytest.approx(1.0)  # 40 days ago is never this month
    assert admin.spend(days=0)["days"] == 1 and admin.spend(days=9999)["days"] == 366

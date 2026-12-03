"""Quota tracking and automatic scheduling across providers (fake providers that run locally)."""

import sqlite3
import time
from datetime import datetime, timezone

import pytest

import neocompute as nc
from neocompute.core.job import JobState
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import ComputeOffer, GPUOffer
from neocompute.core.scheduler import TIER_CREDITS, TIER_FREE, TIER_PAID, TIER_QUOTA, get_scheduler
from neocompute.core.state import StateStore
from neocompute.errors import UnsupportedCapabilityError
from neocompute.providers import register_provider
from neocompute.providers.local import LocalProvider

app = nc.App("sched")


@pytest.fixture(autouse=True)
def auto_mode(isolated_state):
    nc.configure(provider="auto")


@app.function(timeout=1800)
def which():
    return "ran"


@app.function(timeout=1800)
def nap(seconds):
    time.sleep(seconds)
    return seconds


def fake_provider(name, offers, *, policies=(), live=None, max_concurrency=None, fail_submit=False, unsupported=False):
    class Fake(LocalProvider):
        async def offers(self):
            return [o.model_copy(update={"provider": name}) for o in offers]

        def quota_policies(self):
            return list(policies)

        async def live_usage(self):
            return dict(live or {})

        def capabilities(self):
            return super().capabilities().model_copy(update={"max_concurrency": max_concurrency})

        def validate(self, workload):
            if unsupported:
                raise UnsupportedCapabilityError(f"{name} cannot run this")
            super().validate(workload)

        async def submit(self, workload, job_id, offer=None):
            if fail_submit:
                raise RuntimeError(f"{name} is down")
            return await super().submit(workload, job_id, offer)

    Fake.name = name
    register_provider(name, Fake)
    return name


def cpu_offer(**kw):
    return ComputeOffer(provider="x", name=kw.pop("name", "cpu"), cpu=8, memory_gb=32, **kw)


def gpu_offer(**kw):
    return ComputeOffer(provider="x", name="gpu", cpu=8, memory_gb=32, gpu=GPUOffer(type="T4", count=1, vram_gb=16), **kw)


GPU_HOURS = QuotaPolicy(name="gpu", unit="gpu_hours", limit=1.0, period="rolling_7d")
CREDITS = QuotaPolicy(name="credits", unit="usd", limit=1.0, period="monthly")


def test_tiers_rank_free_then_quota_then_credits_then_paid():
    names = [
        fake_provider("t-paid", [gpu_offer(price_per_hour=0.2)]),
        fake_provider("t-credits", [gpu_offer(price_per_hour=0.5, quota="credits")], policies=[CREDITS]),
        fake_provider("t-quota", [gpu_offer(price_per_hour=0.0, quota="gpu")], policies=[GPU_HOURS]),
        fake_provider("t-free", [gpu_offer(price_per_hour=0.0)]),
    ]
    nc.configure(auto_providers=names, free_only=False)
    plan = nc.plan(provider="auto", gpu=1, timeout=1800)
    assert [(c.provider.name, c.tier) for c in plan.candidates] == [
        ("t-free", TIER_FREE),
        ("t-quota", TIER_QUOTA),
        ("t-credits", TIER_CREDITS),
        ("t-paid", TIER_PAID),
    ]
    nc.configure(free_only=True)
    plan = nc.plan(provider="auto", gpu=1, timeout=1800)
    assert "t-paid" not in [c.provider.name for c in plan.candidates]
    assert "costs $0.200/h (free_only is on)" in plan.explain()


def test_smallest_sufficient_hardware_first():
    big = ComputeOffer(provider="x", name="big", cpu=8, memory_gb=32, price_per_hour=0, gpu=GPUOffer(type="A100", count=8, vram_gb=80))
    small = ComputeOffer(provider="x", name="small", cpu=8, memory_gb=32, price_per_hour=0, gpu=GPUOffer(type="T4", count=1, vram_gb=16))
    nc.configure(auto_providers=[fake_provider("t-sizes", [big, small])])
    assert [c.offer.name for c in nc.plan(provider="auto", gpu=1).candidates] == ["small", "big"]
    assert [c.offer.name for c in nc.plan(provider="auto", gpu=nc.GPU(min_vram=40)).candidates] == ["big"]


def test_quota_must_cover_full_timeout():
    nc.configure(auto_providers=[fake_provider("t-q", [gpu_offer(price_per_hour=0.0, quota="gpu")], policies=[GPU_HOURS])])
    assert nc.plan(provider="auto", gpu=1, timeout=3600).candidates
    plan = nc.plan(provider="auto", gpu=1, timeout=7200)
    assert not plan.candidates
    assert "job may need 2.00 GPU-hours but 1.00 left" in plan.explain()


def test_credit_offer_beyond_credit_is_paid():
    nc.configure(auto_providers=[fake_provider("t-c", [gpu_offer(price_per_hour=1.0, quota="credits")], policies=[CREDITS], live={"credits": 0.9})])
    plan = nc.plan(provider="auto", gpu=1, timeout=1800)
    assert not plan.candidates and "beyond free credit" in plan.explain()
    nc.configure(free_only=False)
    assert nc.plan(provider="auto", gpu=1, timeout=1800).candidates[0].tier == TIER_PAID


def test_reservations_and_consumption(isolated_state):
    name = fake_provider("t-res", [cpu_offer(price_per_hour=1.0, quota="credits")], policies=[CREDITS])
    nc.configure(auto_providers=[name])
    first = nap.spawn(0.5)
    (status,) = nc.quotas(name)
    assert status.reserved == pytest.approx(0.5) and status.used == 0
    second = nap.spawn(0.5)
    with pytest.raises(nc.NoEligibleOfferError, match="0.00 left"):
        nap.spawn(0.5)
    assert first.get(timeout=30) == second.get(timeout=30) == 0.5
    (status,) = nc.quotas(name)
    assert status.reserved == 0
    assert 0 < status.used < 0.1  # charged for real runtime (< a few seconds), not the 30-minute timeout
    record = get_scheduler().store.get_job(first.job_id)
    assert record.offer.name == "cpu" and record.quota_name == "credits" and record.runtime_seconds is not None


def test_live_usage_plus_recent_local_consumption():
    name = fake_provider("t-live", [cpu_offer(price_per_hour=1.0, quota="credits")], policies=[CREDITS], live={"credits": 0.25})
    nc.configure(auto_providers=[name])
    (status,) = nc.quotas(name)
    assert status.source == "provider" and status.used == pytest.approx(0.25) and status.remaining == pytest.approx(0.75)


def test_waits_for_concurrency_slot():
    nc.configure(auto_providers=[fake_provider("t-busy", [cpu_offer(price_per_hour=0.0)], max_concurrency=1)])
    first = nap.spawn(1.0)
    start = time.monotonic()
    second = nap.spawn(0.0)  # blocks until the first job is observed finished
    first.get(timeout=30)
    assert second.get(timeout=30) == 0.0
    assert time.monotonic() - start >= 0.5


def test_submission_failure_falls_through_to_next_provider():
    down = fake_provider("t-down", [cpu_offer(price_per_hour=0.0)], fail_submit=True)
    up = fake_provider("t-up", [cpu_offer(price_per_hour=0.0)])
    nc.configure(auto_providers=[down, up])
    call = which.spawn()
    assert call.handle.provider == "t-up" and call.get(timeout=30) == "ran"
    failed = get_scheduler().store.list_jobs(provider="t-down")
    assert failed[0].state is JobState.FAILED and "t-down is down" in failed[0].message


def test_unsupported_provider_is_skipped():
    nc.configure(auto_providers=[fake_provider("t-no", [cpu_offer(price_per_hour=0.0)], unsupported=True), "local"])
    assert which.spawn().handle.provider == "local"
    nc.configure(auto_providers=["t-no"])
    with pytest.raises(UnsupportedCapabilityError, match="t-no cannot run this"):
        which.spawn()


def test_unavailable_providers_are_explained(monkeypatch):
    monkeypatch.setattr("neocompute.providers.kaggle._credentials_present", lambda: False)
    nc.configure(auto_providers=["kaggle", "local"])
    plan = nc.plan(provider="auto")
    assert [c.provider.name for c in plan.candidates] == ["local"]
    assert "kaggle: no credentials" in plan.explain()


def test_quota_windows():
    now = datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)  # a Thursday
    monthly = QuotaPolicy(name="m", unit="usd", limit=1, period="monthly")
    assert monthly.window_start(now) == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert monthly.resets_at(now) == datetime(2027, 1, 1, tzinfo=timezone.utc)
    weekly = QuotaPolicy(name="w", unit="gpu_hours", limit=1, period="weekly", reset_weekday=5)
    assert weekly.window_start(now) == datetime(2026, 11, 28, tzinfo=timezone.utc)
    assert weekly.resets_at(now) == datetime(2026, 12, 5, tzinfo=timezone.utc)
    rolling = QuotaPolicy(name="r", unit="gpu_hours", limit=1, period="rolling_7d")
    assert rolling.window_start(now) == datetime(2026, 11, 26, 15, 30, tzinfo=timezone.utc)
    assert rolling.resets_at(now) is None
    assert QuotaPolicy(name="n", unit="usd", limit=1, period="none").window_start(now) is None


def test_old_database_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, function TEXT, provider TEXT NOT NULL, state TEXT NOT NULL,"
        " failure TEXT, exit_code INTEGER, message TEXT, handle TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO jobs VALUES ('job-old', 'f', 'local', 'succeeded', NULL, 0, NULL, NULL, '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    store = StateStore(path)
    record = store.get_job("job-old")
    assert record.state is JobState.SUCCEEDED and record.reserved == 0 and record.offer is None

"""Price comparison across providers, and GPU model names."""

from __future__ import annotations

import asyncio

import pytest

from neocompute import admin
from neocompute.core.resources import ComputeOffer, GPUOffer, gpu_family


@pytest.mark.parametrize(
    ("name", "family"),
    [
        ("T4", "T4"),
        ("Nvidia T4", "T4"),
        ("NVIDIA A100-SXM4-80GB", "A100"),
        ("A100-40GB", "A100"),
        ("A10G", "A10"),
        ("L40S", "L40S"),
        ("L4", "L4"),
        ("RTX-PRO-6000", "RTX PRO 6000"),
        ("Tesla V100-SXM2-16GB", "V100"),
        ("Mystery X9 24GB", "MYSTERY X9"),
    ],
)
def test_gpu_family(name, family):
    assert gpu_family(name) == family


def offer(provider, name, *, gpu=None, count=1, vram=None, price=None, quota=None, cpu=4.0, memory=16.0, **extra):
    return ComputeOffer(
        provider=provider,
        name=name,
        gpu=GPUOffer(type=gpu, count=count, vram_gb=vram) if gpu else None,
        cpu=cpu,
        memory_gb=memory,
        price_per_hour=price,
        quota=quota,
        **extra,
    ).model_dump(mode="json")


def provider(name, offers, quotas=(), *, ready=True, in_auto=True, reason=None):
    return {
        "name": name,
        "ready": ready,
        "in_auto": in_auto,
        "reason": reason,
        "error": None,
        "offers": list(offers) if ready else [],
        "quotas": list(quotas),
        "max_concurrency": None,
    }


def quota(name, unit, remaining, *, hard=False):
    return {"name": name, "unit": unit, "remaining": remaining, "limit": remaining, "hard": hard}


@pytest.fixture
def catalog():
    return {
        "fetched_at": "2026-12-05T00:00:00+00:00",
        "free_only": True,
        "providers": [
            provider("local", [offer("local", "local", price=0.0, cpu=8)]),
            provider(
                "kaggle",
                [offer("kaggle", "T4x2", gpu="T4", count=2, vram=16, price=0.0, quota="kaggle_gpu")],
                [quota("kaggle_gpu", "gpu_hours", 5.0)],
            ),
            provider(
                "modal",
                [
                    offer("modal", "T4", gpu="T4", vram=16, price=0.5, quota="modal_credits", cpu=64, memory=336),
                    offer("modal", "A100-40GB", gpu="A100-40GB", vram=40, price=2.0, quota="modal_credits", cpu=64, memory=336),
                    offer("modal", "A100-80GB:2", gpu="A100-80GB", count=2, vram=80, price=5.0, quota="modal_credits", cpu=64, memory=336),
                    offer("modal", "cpu", price=0.0, cpu=64, memory=336, cpu_price_per_hour=0.05, memory_price_per_gb_hour=0.01, quota="modal_credits"),
                ],
                [quota("modal_credits", "usd", 3.0)],
            ),
            provider(
                "hf",
                [
                    offer("hf", "a100-large", gpu="Nvidia A100", vram=80, price=2.5),
                    offer("hf", "h100", gpu="H100", vram=80, price=None),
                    offer("hf", "t4-gone", gpu="T4", vram=16, price=0.4, available=False, unavailable_reason="sold out"),
                ],
                in_auto=False,
            ),
            provider(
                "colab",
                [offer("colab", "a100", gpu="A100", vram=40, price=1.2, quota="colab_units")],
                [quota("colab_units", "usd", 0.0, hard=True)],
            ),
            provider("thunder", [], ready=False, reason="no credentials (run `ncpt login thunder`)"),
        ],
    }


def rows_by_name(result):
    return {(r["provider"], r["offer"]): r for r in result["rows"]}


def test_compare_gpu_model_across_providers(catalog):
    result = admin.compare_prices(catalog, gpu="a100-80gb", hours=2)
    assert result["query"]["gpu"] == "A100"
    rows = rows_by_name(result)
    # Every A100 variant, from every ready provider; the used-up hard allowance is unavailable.
    assert set(rows) == {("modal", "A100-40GB"), ("modal", "A100-80GB:2"), ("hf", "a100-large")}
    assert [r["offer"] for r in result["rows"]] == ["A100-40GB", "a100-large", "A100-80GB:2"]  # cheapest per hour first

    modal = rows[("modal", "A100-40GB")]
    assert modal["hourly_usd"] == pytest.approx(2.0)
    assert modal["tier"] == "credits" and modal["covered_hours"] == pytest.approx(1.5)
    assert modal["list_usd"] == pytest.approx(4.0)
    assert modal["your_usd"] == pytest.approx(1.0)  # $3 credit covers 1.5 of 2 hours
    assert modal["free_only_blocks"] is False

    pair = rows[("modal", "A100-80GB:2")]
    assert pair["gpu_count"] == 2 and pair["per_gpu_hour_usd"] == pytest.approx(2.5)

    hf = rows[("hf", "a100-large")]
    assert hf["tier"] == "paid" and hf["your_usd"] == pytest.approx(5.0)
    assert hf["free_only_blocks"] is True and hf["in_auto"] is False

    assert result["providers_missing"] == [{"name": "thunder", "reason": "no credentials (run `ncpt login thunder`)"}]
    assert "thunder" not in result["providers_compared"]


def test_compare_count_unavailable_and_unknown_prices(catalog):
    assert [r["offer"] for r in admin.compare_prices(catalog, gpu="A100", gpu_count=2)["rows"]] == ["A100-80GB:2"]

    with_all = rows_by_name(admin.compare_prices(catalog, gpu="A100", include_unavailable=True))
    colab = with_all[("colab", "a100")]
    assert colab["available"] is False and "used up" in colab["unavailable_reason"]

    h100 = admin.compare_prices(catalog, gpu="H100")["rows"]
    assert h100[0]["tier"] == "unknown" and h100[0]["hourly_usd"] is None and h100[0]["your_usd"] is None

    t4 = rows_by_name(admin.compare_prices(catalog, gpu="T4", include_unavailable=True))
    assert t4[("hf", "t4-gone")]["available"] is False and t4[("hf", "t4-gone")]["unavailable_reason"] == "sold out"
    assert ("hf", "t4-gone") not in rows_by_name(admin.compare_prices(catalog, gpu="T4"))


def test_compare_free_allowance_in_gpu_hours(catalog):
    kaggle = rows_by_name(admin.compare_prices(catalog, gpu="T4", hours=3))[("kaggle", "T4x2")]
    assert kaggle["tier"] == "free quota" and kaggle["covered_hours"] == pytest.approx(5.0)
    assert kaggle["your_usd"] == 0
    # Longer than the allowance: a free offer can't be paid for past it.
    longer = rows_by_name(admin.compare_prices(catalog, gpu="T4", hours=8))[("kaggle", "T4x2")]
    assert longer["your_usd"] is None and longer["covered_hours"] == pytest.approx(5.0)


def test_compare_cpu_prices_usage_billing_and_minimums(catalog):
    result = admin.compare_prices(catalog, gpu="cpu", cpu=8, memory=10)
    rows = rows_by_name(result)
    assert set(rows) == {("local", "local"), ("modal", "cpu")}
    assert rows[("modal", "cpu")]["hourly_usd"] == pytest.approx(0.05 * 8 + 0.01 * 10)
    assert rows[("modal", "cpu")]["metered"] is True
    assert rows[("local", "local")]["tier"] == "free"
    assert admin.compare_prices(catalog, gpu=None)["query"]["gpu"] == "cpu"
    assert not admin.compare_prices(catalog, gpu="cpu", cpu=100)["rows"]


def test_compare_lists_choices_cheapest_model_first(catalog):
    choices = {c["family"]: c for c in admin.compare_prices(catalog)["choices"]}
    assert list(choices)[:3] == ["cpu", "T4", "A100"]
    assert choices["T4"]["min_per_gpu_hour"] == 0.0 and choices["T4"]["counts"] == [1, 2]
    assert choices["A100"]["min_per_gpu_hour"] == pytest.approx(1.2)  # list price, allowance aside
    assert choices["A100"]["providers"] == ["colab", "hf", "modal"]
    assert choices["H100"]["min_per_gpu_hour"] is None


def test_offer_catalog_reads_every_ready_provider(monkeypatch):
    from neocompute import providers
    from neocompute.providers.local import LocalProvider

    class NotSetUp(LocalProvider):
        name = "notsetup"

        @classmethod
        def availability(cls, options):
            return "no credentials"

    # Only local and a provider that isn't set up: never reach a real account from tests.
    monkeypatch.setitem(providers._registry, "notsetup", NotSetUp)
    monkeypatch.setattr(admin, "available_providers", lambda: ["local", "notsetup"])
    catalog = asyncio.run(admin.offer_catalog())
    assert {p["name"]: p["reason"] for p in catalog["providers"]}["notsetup"] == "no credentials"
    by_name = {p["name"]: p for p in catalog["providers"]}
    assert by_name["local"]["ready"] and by_name["local"]["offers"][0]["price_per_hour"] == 0
    for p in catalog["providers"]:
        assert p["ready"] or p["reason"] or p["error"]
    result = admin.compare_prices(catalog, gpu="cpu")
    assert ("local", by_name["local"]["offers"][0]["name"]) in rows_by_name(result)

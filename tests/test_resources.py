import pytest

from neocompute.core.resources import GPU, ComputeOffer, GPUOffer, ResourceSpec, gpu_type_matches
from neocompute.core.scheduler import eligible_offers


def offer(**kw):
    defaults = dict(provider="p", name="o", cpu=8, memory_gb=32, price_per_hour=0.0)
    return ComputeOffer(**{**defaults, **kw})


def test_gpu_coerce():
    assert GPU.coerce(None) is None
    assert GPU.coerce(False) is None
    assert GPU.coerce(True) == GPU()
    assert GPU.coerce(2) == GPU(count=2)
    assert GPU.coerce("A100:4") == GPU(type="A100", count=4)
    g = GPU(count=1, min_vram=16)
    assert GPU.coerce(g) is g
    with pytest.raises(TypeError):
        GPU.coerce(1.5)


@pytest.mark.parametrize(
    "wanted, offered, ok",
    [
        ("A100", "NVIDIA A100-SXM4-80GB", True),
        ("A10", "NVIDIA A100-SXM4-80GB", False),
        ("A10", "NVIDIA A10G", True),
        ("T4", "Tesla T4", True),
        ("h100", "NVIDIA H100 80GB HBM3", True),
        ("L4", "NVIDIA L40S", False),
    ],
)
def test_gpu_type_matching(wanted, offered, ok):
    assert gpu_type_matches(wanted, offered) is ok


def test_offer_matching():
    gpu_offer = offer(gpu=GPUOffer(type="Tesla T4", count=2, vram_gb=15))
    assert gpu_offer.satisfies(ResourceSpec())
    assert gpu_offer.satisfies(ResourceSpec(gpu=GPU(count=2, type="T4")))
    assert not gpu_offer.satisfies(ResourceSpec(gpu=GPU(count=3)))
    assert "15 GB VRAM < 16 GB" in gpu_offer.mismatches(ResourceSpec(gpu=GPU(min_vram=16)))
    assert not offer().satisfies(ResourceSpec(gpu=GPU()))
    assert not offer(cpu=None).satisfies(ResourceSpec(cpu=1))  # unknown does not satisfy
    assert not offer(memory_gb=16).satisfies(ResourceSpec(memory_gb=32))
    assert not offer(max_timeout=600).satisfies(ResourceSpec(timeout=3600))
    assert not offer(available=False).satisfies(ResourceSpec())
    unknown_vram = offer(gpu=GPUOffer(type="T4", count=1))
    assert unknown_vram.mismatches(ResourceSpec(gpu=GPU(min_vram=8))) == ["GPU memory unknown"]


def test_free_only_rejects_unknown_and_paid():
    free, paid, unknown = offer(name="free"), offer(name="paid", price_per_hour=1.2), offer(name="unk", price_per_hour=None)
    eligible, rejected = eligible_offers([unknown, paid, free], ResourceSpec(), free_only=True)
    assert [o.name for o in eligible] == ["free"]
    assert any("cost unknown" in r for r in rejected)
    assert any("$1.2/h" in r for r in rejected)

    eligible, _ = eligible_offers([unknown, paid, free], ResourceSpec(), free_only=False)
    assert [o.name for o in eligible] == ["free", "paid", "unk"]

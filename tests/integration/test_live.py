"""Live tests against real provider accounts. Skipped unless asked for.

Run them with::

    NEOCOMPUTE_INTEGRATION=1 NEOCOMPUTE_INTEGRATION_PROVIDERS=kaggle,modal \\
        NEOCOMPUTE_INTEGRATION_STORAGE=s3://bucket/prefix  pytest tests/integration -v

``free_only`` stays on: a provider without free room is skipped, never
billed, unless ``NEOCOMPUTE_INTEGRATION_PAID=1`` turns it off (this spends
money on paid providers). ``NEOCOMPUTE_INTEGRATION_CONFIG`` (optional) names a
TOML file whose ``[providers.<name>]`` tables are used as provider options.
``NEOCOMPUTE_INTEGRATION_STATE_DIR`` records the jobs in that state directory
(e.g. your real ``~/.neocompute``, so ``ncpt dashboard`` shows them and quota
use is tracked) instead of a throwaway one, and ``NEOCOMPUTE_INTEGRATION_KEEP=1``
leaves finished jobs for you to inspect (``ncpt cleanup`` removes them later).
``scripts/live_test.py`` sets all of these from ``.env``.
``NEOCOMPUTE_INTEGRATION_STORAGE`` is the home. Remote providers refuse to
run without one, so set it for anything but ``local``. ``test_contract`` runs
the provider contract (``tests/contract.py``) for real, cancellation included.
Each test cleans up its jobs.
Expect minutes per provider: remote jobs queue and install packages.
"""

from __future__ import annotations

import asyncio
import os
import tomllib
from pathlib import Path

import pytest

import contract
import neocompute as nc
from neocompute.engine import jobcontext
from neocompute.providers import get_provider, provider_availability

pytestmark = pytest.mark.integration

if os.environ.get("NEOCOMPUTE_INTEGRATION") != "1":
    pytest.skip("live tests are off (set NEOCOMPUTE_INTEGRATION=1)", allow_module_level=True)

PROVIDERS = [p.strip() for p in os.environ.get("NEOCOMPUTE_INTEGRATION_PROVIDERS", "local").split(",") if p.strip()]
STORAGE = os.environ.get("NEOCOMPUTE_INTEGRATION_STORAGE")
TIMEOUT = int(os.environ.get("NEOCOMPUTE_INTEGRATION_TIMEOUT", "1800"))
PAID = os.environ.get("NEOCOMPUTE_INTEGRATION_PAID") == "1"
_options_file = os.environ.get("NEOCOMPUTE_INTEGRATION_CONFIG")
STATE_DIR = os.environ.get("NEOCOMPUTE_INTEGRATION_STATE_DIR")
KEEP = os.environ.get("NEOCOMPUTE_INTEGRATION_KEEP") == "1"
OPTIONS = tomllib.loads(Path(_options_file).read_text(encoding="utf-8")).get("providers", {}) if _options_file else {}

app = nc.App("integration")


@app.function(timeout=600)
def square(x):
    import platform

    return x * x, platform.python_version()


@app.function(timeout=600)
def fails():
    raise ArithmeticError("expected failure")


@app.function(timeout=600, volumes={"/data": nc.Volume("neocompute-integration")})
def bump():
    path = nc.resolve_path("/data/counter")
    n = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(n))
    nc.checkpoint.save(n)
    return n


@pytest.fixture(params=PROVIDERS)
def provider(request, isolated_state):
    name = request.param
    _configure(name)
    reason = provider_availability(name) or jobcontext.storage_reach(get_provider(name), jobcontext.home_storage(nc.get_config()))
    if reason:
        pytest.skip(f"{name}: {reason}")
    plan = nc.plan(provider=name, timeout=600)
    if not any(c.offer.gpu is None for c in plan.candidates):
        pytest.skip(_no_offer(name, "CPU", plan))
    calls = []
    yield name, calls
    _cleanup(name, calls)


def _no_offer(name, kind, plan):
    """Why no offer fits: the reasons that matter for ``kind`` first, then the full plan."""
    relevant = [r for r in plan.rejected if kind != "GPU" or "no GPU" not in r]
    if kind == "GPU" and not relevant:
        reason = "it has no GPUs"
    elif relevant:
        reason = relevant[0].split(": ", 1)[-1] + (f" (and {len(relevant) - 1} more)" if len(relevant) > 1 else "")
    else:
        reason = "no offers"
    if not PAID and any("free_only is on" in r for r in relevant):
        reason += "; --paid allows paid offers"
    return f"{name} has no {'usable' if PAID else 'free'} {kind} offer: {reason}\n{plan.explain()}"


def _configure(name):
    extra = {"state_dir": STATE_DIR} if STATE_DIR else {}
    nc.configure(provider=name, free_only=not PAID, home=STORAGE, poll_interval=5, providers=OPTIONS, **extra)


def _cleanup(name, calls):
    if KEEP:
        return
    for call in calls:
        try:
            asyncio.run(get_provider(name).cleanup(call.handle))
        except Exception as exc:  # cleanup problems must not hide the test result
            print(f"cleanup of {call.job_id} failed: {exc}")


@pytest.fixture(params=PROVIDERS)
def gpu_provider(request, isolated_state):
    """The provider and its cheapest usable single-GPU offer; skips if it has none."""
    name = request.param
    _configure(name)
    reason = provider_availability(name)
    if reason:
        pytest.skip(f"{name}: {reason}")
    plan = nc.plan(provider=name, gpu=True, timeout=600)
    if not plan.candidates:
        pytest.skip(_no_offer(name, "GPU", plan))
    # The scheduler prefers the smallest GPU; here the lowest known price wins, then the smaller GPU.
    best = min(
        plan.candidates,
        key=lambda c: (c.hourly_cost is None, c.hourly_cost or 0, c.offer.gpu.count, c.offer.gpu.vram_gb or 0),
    )
    print(f"cheapest GPU on {name}: {best.describe()}")
    calls = []
    yield name, calls, best.offer
    _cleanup(name, calls)


def _gpu_probe():
    import subprocess

    out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, check=True).stdout
    return out.strip().splitlines()


def test_gpu_round_trip(gpu_provider):
    """Run on the cheapest GPU the provider offers and check the job sees one."""
    name, calls, offer = gpu_provider
    fn = app.function(timeout=600, gpu=nc.GPU(type=offer.gpu.type, count=1))(_gpu_probe)
    call = fn.spawn()
    calls.append(call)
    gpus = call.get(timeout=TIMEOUT)
    print(f"{name}/{offer.name} saw: {gpus}")
    assert gpus and all("GPU" in line for line in gpus)


def test_round_trip(provider):
    name, calls = provider
    call = square.spawn(12)
    calls.append(call)
    value, python = call.get(timeout=TIMEOUT)
    assert value == 144
    assert python.rsplit(".", 1)[0] == ".".join(map(str, __import__("sys").version_info[:2]))


def test_application_error(provider):
    name, calls = provider
    call = fails.spawn()
    calls.append(call)
    with pytest.raises(ArithmeticError, match="expected failure"):
        call.get(timeout=TIMEOUT)


def test_contract(provider):
    name, _ = provider
    contract.check(name, timeout=TIMEOUT)


def test_volume_and_checkpoint(provider):
    name, calls = provider
    volume = nc.Volume("neocompute-integration")
    call = bump.spawn()
    calls.append(call)
    n = call.get(timeout=TIMEOUT)
    assert n >= 1 and "counter" in volume.ls()


def _make_rows(dest):
    (dest / "rows.txt").write_text("a\nb\nc")


@app.function(timeout=600, volumes={"/rows": nc.Volume("neocompute-integration-rows", source=_make_rows)})
def count_rows():
    return len(nc.resolve_path("/rows/rows.txt").read_text().split())


def test_source_volume(provider):
    _, calls = provider
    for _ in range(2):  # the second job reuses the build where the provider keeps one
        call = count_rows.spawn()
        calls.append(call)
        assert call.get(timeout=TIMEOUT) == 3

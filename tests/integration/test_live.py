"""Live tests against real provider accounts. Skipped unless asked for.

Run them with::

    NEOCOMPUTE_INTEGRATION=1 NEOCOMPUTE_INTEGRATION_PROVIDERS=kaggle,modal \\
        NEOCOMPUTE_INTEGRATION_STORAGE=s3://bucket/prefix  pytest tests/integration -v

``free_only`` stays on: a provider without free room is skipped, never
billed. ``NEOCOMPUTE_INTEGRATION_STORAGE`` (optional) enables the volume
and checkpoint tests on remote providers. Each test cleans up its jobs.
Expect minutes per provider: remote jobs queue and install packages.
"""

from __future__ import annotations

import asyncio
import os

import pytest

import neocompute as nc
from neocompute.providers import get_provider, provider_availability

pytestmark = pytest.mark.integration

if os.environ.get("NEOCOMPUTE_INTEGRATION") != "1":
    pytest.skip("live tests are off (set NEOCOMPUTE_INTEGRATION=1)", allow_module_level=True)

PROVIDERS = [p.strip() for p in os.environ.get("NEOCOMPUTE_INTEGRATION_PROVIDERS", "local").split(",") if p.strip()]
STORAGE = os.environ.get("NEOCOMPUTE_INTEGRATION_STORAGE")
TIMEOUT = int(os.environ.get("NEOCOMPUTE_INTEGRATION_TIMEOUT", "1800"))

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
    reason = provider_availability(name)
    if reason:
        pytest.skip(f"{name}: {reason}")
    nc.configure(provider=name, free_only=True, storage=STORAGE, poll_interval=5)
    plan = nc.plan(provider=name, timeout=600)
    if not plan.candidates:
        pytest.skip(f"{name} has no free offer now:\n  {plan.explain()}")
    calls = []
    yield name, calls
    for call in calls:
        try:
            asyncio.run(get_provider(name).cleanup(call.handle))
        except Exception as exc:  # cleanup problems must not hide the test result
            print(f"cleanup of {call.job_id} failed: {exc}")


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


def test_volume_and_checkpoint(provider):
    name, calls = provider
    if name != "local" and not STORAGE:
        pytest.skip("set NEOCOMPUTE_INTEGRATION_STORAGE for volumes on remote providers")
    volume = nc.Volume("neocompute-integration")
    before = volume.version()
    call = bump.spawn()
    calls.append(call)
    assert call.get(timeout=TIMEOUT) >= 1
    assert volume.version() == before + 1

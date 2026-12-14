"""The provider contract, as a test suite every remote provider runs.

``check(name)`` runs the same code on provider ``name`` and checks it
behaves as on any other provider (see ``neocompute.providers.base``):

* it declares every capability in ``CONTRACT``;
* a result comes back, and the function's output is in its logs;
* an exception in the function comes back as itself and is not retried;
* a writable volume lives in the home and keeps its contents across jobs;
* checkpoints are written to the home;
* a running job can be cancelled.

``check_spot(name, preempt)`` is the spot part, for providers that have spot
offers: a machine is taken back mid-job, and the call finishes on another one
from its checkpoint, without using up ``max_attempts``.

The caller registers the provider (a fake, or a real account), sets a home it
can reach and anything else it needs (``free_only=False`` for paid offers),
then calls ``check``. Each provider's test module does this for its fake;
``tests/integration/test_live.py`` does it against real accounts.
"""

from __future__ import annotations

import asyncio
import time

import neocompute as nc
from neocompute.core.job import FailureKind, JobState
from neocompute.engine.jobcontext import home_storage
from neocompute.engine.scheduler import get_scheduler
from neocompute.providers import get_provider

app = nc.App("contract")

VOLUME = "contract-counter"
CONTRACT = ("custom_images", "code_mounts", "volumes", "secrets", "cancellation", "logs")


@app.function(timeout=600)
def echo(x):
    print(f"contract-echo {x}")
    return {"x": x}


class ContractError(Exception):
    pass


@app.function(timeout=600)
def raises():
    raise ContractError("raised on purpose")


@app.function(timeout=600, volumes={"/data": nc.Volume(VOLUME)})
def bump():
    path = nc.resolve_path("/data/n")
    n = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(n))
    nc.checkpoint.save({"n": n})
    return n, nc.checkpoint.names()


@app.function(timeout=600)
def sleeper():
    time.sleep(300)


def _home_has(key: str) -> bool:
    return asyncio.run(home_storage(nc.get_config()).exists(key))


def check(name: str, timeout: float = 120, cancel: bool = True) -> None:
    nc.configure(provider=name, keep_checkpoints=True)
    provider = get_provider(name)
    caps = provider.capabilities()
    missing = [c for c in CONTRACT if not getattr(caps, c) and not (c == "custom_images" and provider.local_filesystem)]
    assert not missing, f"{name} does not declare {missing}"

    # Results and logs
    call = echo.spawn(7)
    assert call.get(timeout=timeout) == {"x": 7}
    assert call.handle.provider == name
    assert "contract-echo 7" in call.logs()

    # Application errors come back as themselves, once
    call = raises.spawn()
    try:
        call.get(timeout=timeout)
    except ContractError as exc:
        assert "raised on purpose" in str(exc)
    else:
        raise AssertionError("the function's exception did not come back")
    assert len(get_scheduler().store.call_jobs(call.call_id)) == 1, "application errors must not be retried"

    # Writable volumes and checkpoints live in the home
    first = bump.spawn()
    n1, names = first.get(timeout=timeout)
    second = bump.spawn()
    n2, _ = second.get(timeout=timeout)
    assert n2 == n1 + 1, "the writable volume lost its contents between jobs"
    assert names == ["latest"]
    assert "n" in nc.Volume(VOLUME).ls()
    assert _home_has(f"volumes/{VOLUME}"), "the writable volume is not in the home"
    assert _home_has(f"checkpoints/{first.call_id}/latest.pkl"), "the checkpoint is not in the home"

    # Cancellation
    if cancel:
        call = sleeper.spawn()
        call.cancel()
        assert call.status().state is JobState.CANCELLED
        try:
            call.get(timeout=10)
        except nc.JobCancelledError:
            pass
        else:
            raise AssertionError("a cancelled call returned a result")
        asyncio.run(provider.cleanup(call.handle))


SPOT_VOLUME = "contract-spot"


@app.function(timeout=600, spot="only", max_attempts=1, volumes={"/data": nc.Volume(SPOT_VOLUME)})
def resumable():
    """Runs until its machine is taken back, then finishes from the checkpoint on the next one."""
    state = nc.checkpoint.load(default={"step": 0})
    if nc.checkpoint.attempt() > 1:
        return state["step"], nc.resolve_path("/data/unsaved").read_text()
    for step in range(1, 6000):
        nc.checkpoint.autosave(lambda: {"step": step}, every=3600)
        if step == 1:  # from here on, only the notice saves the file and the checkpoint
            nc.resolve_path("/data/started").write_text("yes")
            nc.Volume(SPOT_VOLUME).commit()
            nc.resolve_path("/data/unsaved").write_text("kept")
        time.sleep(0.05)


def check_spot(name: str, preempt, timeout: float = 120) -> None:
    """For providers with spot offers. ``preempt(handle)`` takes the job's machine back, with notice."""
    nc.configure(provider=name)
    assert get_provider(name).capabilities().spot
    offers = asyncio.run(get_provider(name).offers())
    assert any(o.spot for o in offers) and all(o.name.startswith("spot/") == o.spot for o in offers)

    call = resumable.spawn()
    first = call.handle
    deadline = time.monotonic() + timeout
    while "started" not in nc.Volume(SPOT_VOLUME).ls():
        assert time.monotonic() < deadline, "the job never started:\n" + call.logs()
        time.sleep(0.2)
    preempt(first)
    step, unsaved = call.get(timeout=timeout)
    assert step >= 1, "the checkpoint was not saved on notice"
    assert unsaved == "kept", "the volume was not committed on notice"

    jobs = get_scheduler().store.call_jobs(call.call_id)
    assert [(j.attempt, j.failure) for j in jobs] == [(1, FailureKind.PREEMPTED), (2, None)]
    assert all(j.offer.spot for j in jobs)

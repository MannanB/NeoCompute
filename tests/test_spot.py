"""Spot machines: which offers a job gets, and what happens when a machine is taken back."""

from __future__ import annotations

import os
import signal
import time

import pytest

import neocompute as nc
from neocompute.engine import call as call_module
from neocompute.core.job import FailureKind, JobState, JobStatus
from neocompute.core.resources import ComputeOffer, ResourceSpec
from neocompute.engine.scheduler import get_scheduler
from neocompute.providers import register_provider
from neocompute.providers.local import LocalProvider
from neocompute.runtime import interrupt

app = nc.App("spot")

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows processes cannot be asked to stop")


@pytest.fixture
def market(remote_home):
    """A provider with paid on-demand and spot offers, run here. ``sold_out`` offers refuse jobs."""

    class Market(LocalProvider):
        name = "market"
        local_filesystem = False
        prices = {"small": 1.0, "spot/small": 0.4, "spot/other": 0.5}
        sold_out: set[str] = set()
        ran: list[str] = []

        async def offers(self):
            return [
                ComputeOffer(provider="market", name=n, cpu=2, memory_gb=4, price_per_hour=p, spot=n.startswith("spot/"))
                for n, p in self.prices.items()
            ]

        async def submit(self, workload, job_id, offer=None):
            if offer.name in self.sold_out:
                raise nc.InfrastructureError("none free")
            self.ran.append(offer.name)
            return await super().submit(workload, job_id, offer)

    Market.sold_out, Market.ran = set(), []
    register_provider("market", Market)
    nc.configure(provider="market", free_only=False)
    return Market


@pytest.fixture
def quick_recovery(monkeypatch):
    monkeypatch.setattr(call_module, "RECOVERY_DELAY", 0.1)


def lose_machine():
    """What a job sees when its spot machine is taken back with notice."""
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(30)


# Choosing


def names(**kwargs):
    return [c.offer.name for c in nc.plan(**kwargs).candidates]


def test_spot_is_opt_in(market):
    assert names() == ["small"]
    assert "2 spot offer(s) fit, but the job does not allow spot" in nc.plan().explain()
    assert names(spot=True) == ["spot/small", "spot/other", "small"]  # cheapest first, on-demand as the fallback
    assert names(spot="only") == ["spot/small", "spot/other"]
    nc.configure(spot=True)
    assert names()[0] == "spot/small" and names(spot=False) == ["small"]


def test_spot_only_still_uses_free_hardware():
    nc.configure(provider="local")
    assert names(spot="only") == ["local-subprocess"]


def test_spot_setting_is_validated(monkeypatch):
    with pytest.raises(ValueError):
        ResourceSpec(spot="always")
    from neocompute.config import Config

    monkeypatch.setenv("NEOCOMPUTE_SPOT", "only")
    assert Config().spot == "only"
    monkeypatch.setenv("NEOCOMPUTE_SPOT", "1")
    assert Config().spot is True


def test_free_only_blocks_paid_spot(market):
    nc.configure(free_only=True)
    assert names(spot=True) == []


def test_recent_preemptions_push_an_offer_down(market):
    store = get_scheduler().store
    offer = ComputeOffer(provider="market", name="spot/small", price_per_hour=0.4, spot=True)
    for i in range(4):
        store.create_job(f"job-{i}", provider="market", function="f", offer=offer)
        store.update_status(f"job-{i}", JobStatus(state=JobState.FAILED, failure=FailureKind.PREEMPTED))
        if i == 0:
            plan = nc.plan(spot=True)
            assert [c.offer.name for c in plan.candidates] == ["spot/other", "spot/small", "small"]  # 0.4 x 1.5 > 0.5
            assert "taken back 1x" in plan.candidates[1].describe()
    assert names(spot=True) == ["spot/other", "small", "spot/small"]  # 0.4 x 3 > 1.0: on-demand is the better deal


# Losing the machine


def test_preemptions_do_not_use_up_attempts(market):
    @app.function(spot=True, max_attempts=1)
    def f():
        if nc.checkpoint.attempt() < 4:
            lose_machine()
        return nc.checkpoint.attempt()

    call = f.spawn()
    assert call.get(timeout=60) == 4
    assert len(market.ran) == 4 and market.ran[0] == "spot/small"
    jobs = get_scheduler().store.call_jobs(call.call_id)
    assert [j.failure for j in jobs] == [FailureKind.PREEMPTED] * 3 + [None]


def test_real_failures_still_count(market):
    @app.function(spot=True, max_attempts=2)
    def f():
        if nc.checkpoint.attempt() == 1:
            lose_machine()
        os._exit(9)

    call = f.spawn()
    with pytest.raises(nc.InfrastructureError) as caught:
        call.get(timeout=60)
    assert not isinstance(caught.value, nc.PreemptedError)
    assert call.attempt == 3  # one preemption and two crashes


def test_ends_on_demand_after_max_preemptions(market):
    nc.configure(max_preemptions=1)

    @app.function(spot=True)
    def f():
        if nc.checkpoint.attempt() < 3:
            lose_machine()
        return "done"

    assert f.remote() == "done"
    assert [n.startswith("spot/") for n in market.ran] == [True, True, False]


def test_spot_only_fails_after_max_preemptions(market):
    nc.configure(max_preemptions=1)

    @app.function(spot="only")
    def f():
        lose_machine()

    with pytest.raises(nc.PreemptedError) as caught:
        f.remote()
    assert len(market.ran) == 2 and "max_preemptions is 1" in "".join(caught.value.__notes__)


def test_falls_back_to_on_demand_when_spot_sells_out(market):
    market.sold_out.update({"spot/small", "spot/other"})

    @app.function(spot=True)
    def f():
        return 1

    assert f.remote() == 1 and market.ran == ["small"]


def test_waits_for_spot_to_come_back(market, quick_recovery, tmp_path):
    @app.function(spot="only")
    def f():
        if nc.checkpoint.attempt() == 1:
            time.sleep(1.5)
            lose_machine()
        return "back"

    call = f.spawn()
    market.sold_out.update({"spot/small", "spot/other"})
    with pytest.raises(TimeoutError, match="waiting for another"):
        call.get(timeout=4)
    market.sold_out.clear()
    again = nc.FunctionCall.from_id(call.call_id)  # e.g. from another process
    assert again.get(timeout=60) == "back"


def test_gives_up_after_spot_wait(market, quick_recovery):
    nc.configure(spot_wait=0.3)

    @app.function(spot="only")
    def f():
        time.sleep(1.5)
        lose_machine()

    call = f.spawn()
    market.sold_out.update({"spot/small", "spot/other"})
    with pytest.raises(nc.PreemptedError) as caught:
        call.get(timeout=30)
    assert "none free" in "".join(caught.value.__notes__)


# Saving work on notice


def test_autosave_on_notice_resumes_at_the_same_step(market):
    @app.function(spot=True)
    def train(steps):
        state = nc.checkpoint.load(default={"step": 0, "seen": []})
        seen = state["seen"]
        for step in range(state["step"], steps):
            if step == 3 and nc.checkpoint.attempt() == 1:
                os.kill(os.getpid(), signal.SIGTERM)
            seen.append(step)  # a step in progress is finished, not cut short
            nc.checkpoint.autosave(lambda: {"step": step + 1, "seen": seen}, every=3600)
        return seen, nc.checkpoint.attempt()

    assert train.remote(6) == ([0, 1, 2, 3, 4, 5], 2)


def test_interrupted_lets_the_function_save_its_own_way(market):
    @app.function(spot=True, volumes={"/runs": nc.Volume("runs")})
    def train():
        path = nc.resolve_path("/runs/last")
        if path.exists():
            return path.read_text()
        assert nc.checkpoint.interrupted() is False
        os.kill(os.getpid(), signal.SIGTERM)
        while not nc.checkpoint.interrupted():
            time.sleep(0.05)
        path.write_text("mine")
        raise nc.checkpoint.Interrupted

    assert train.remote() == "mine"


def test_function_that_never_checks_is_stopped_and_its_volume_kept(market):
    @app.function(spot=True, volumes={"/data": nc.Volume("d")})
    def f():
        path = nc.resolve_path("/data/x")
        if path.exists():
            return path.read_text()
        path.write_text("written")
        try:
            lose_machine()
        except Exception:
            return "swallowed"  # Interrupted is not an Exception

    assert f.remote() == "written"


def test_cooperative_function_that_stalls_is_stopped_after_the_grace_period(monkeypatch):
    monkeypatch.setattr(interrupt, "GRACE", 0.3)
    with interrupt.guard():
        interrupt.cooperate()
        started = time.monotonic()
        with pytest.raises(interrupt.Interrupted):
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)  # the same notice twice changes nothing
            time.sleep(10)
        assert 0.2 < time.monotonic() - started < 5
        assert interrupt.requested()


def test_a_checkpoint_being_written_is_finished():
    done = False
    with interrupt.guard():
        with pytest.raises(interrupt.Interrupted):
            with interrupt.shield():
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.1)
                done = True
            pytest.fail("should have stopped right after the block")
    assert done
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_timeouts_save_too_but_are_still_timeouts(market):
    @app.function(timeout=3, spot=True, volumes={"/data": nc.Volume("t")})
    def f():
        nc.resolve_path("/data/x").write_text("x")
        time.sleep(60)

    with pytest.raises(nc.FunctionTimeoutError):
        f.remote()
    assert nc.Volume("t").ls() == ["x"]
    assert len(market.ran) == 1


def test_stopped_on_demand_machine_is_a_plain_infrastructure_failure(market):
    @app.function(max_attempts=1)
    def f():
        lose_machine()

    with pytest.raises(nc.InfrastructureError, match="stopped by its machine") as caught:
        f.remote()
    assert not isinstance(caught.value, nc.PreemptedError)


def test_preemptions_are_not_failures_in_the_summary(market):
    from neocompute import admin

    @app.function(spot=True)
    def f():
        if nc.checkpoint.attempt() == 1:
            lose_machine()

    f.remote()
    totals = admin.spend()["totals"]
    assert (totals["succeeded"], totals["failed"], totals["preempted"], totals["success_rate"]) == (1, 0, 1, 1.0)


def test_directory_checkpoints_round_trip(tmp_path):
    @app.function()
    def f():
        (tmp_path / "src" / "sub").mkdir(parents=True)
        (tmp_path / "src" / "sub" / "w.bin").write_bytes(b"weights")
        assert nc.checkpoint.save_dir(tmp_path / "src")
        assert nc.checkpoint.load_dir(tmp_path / "out")
        return (tmp_path / "out" / "sub" / "w.bin").read_bytes()

    assert f.remote() == b"weights"


def test_forked_children_can_still_be_terminated():
    """DataLoader and Pool stop their workers with SIGTERM: that must not look like a notice."""
    with interrupt.guard():
        interrupt.cooperate()
        pid = os.fork()
        if pid == 0:
            time.sleep(30)
            os._exit(0)
        time.sleep(0.2)
        os.kill(pid, signal.SIGTERM)
        _, status = os.waitpid(pid, 0)
        assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGTERM
        assert not interrupt.requested()


def test_cli_plan_and_status(market):
    from typer.testing import CliRunner

    from neocompute.cli import app as cli

    run = CliRunner().invoke
    out = run(cli, ["plan", "--provider", "market"]).output
    assert "market/small" in out and "does not allow spot" in out.replace("\n", " ")
    assert "market/spot/small" in run(cli, ["plan", "--provider", "market", "--spot", "yes"]).output
    assert run(cli, ["plan", "--spot", "maybe"]).exit_code == 1

    @app.function(spot="only")
    def f():
        lose_machine()

    nc.configure(max_preemptions=0)
    call = f.spawn()
    with pytest.raises(nc.PreemptedError):
        call.get(timeout=30)
    assert "preempted" in run(cli, ["jobs"]).output
    assert "taken back" not in run(cli, ["status", call.call_id]).output  # it gave up: nothing left to resume
    call_module.call_file(call.call_id).write_bytes(b"")
    out = run(cli, ["status", call.call_id]).output
    assert "taken back" in out and f"ncpt result {call.call_id}" in out

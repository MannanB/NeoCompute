"""Warm containers: reuse, concurrency, batching, class setup once, scaling down, and losing a container."""

import os
import signal
import time
from pathlib import Path

import pytest

import neocompute as nc
from neocompute.api.pool import PoolSettings, pool_for
from neocompute.core.job import JobState

app = nc.App("pools")


@app.function(scaledown_window=2)
def pid_of(x):
    return x, os.getpid()


@app.function(scaledown_window=2, max_containers=1)
@nc.concurrent(max_inputs=4)
def slow_pid(x):
    time.sleep(0.5)
    return x, os.getpid()


@app.function(scaledown_window=2, max_containers=1)
@nc.batched(max_batch_size=4, wait_ms=300)
def add_one(xs, ys):
    return [(x + y, len(xs)) for x, y in zip(xs, ys)]


@app.function(scaledown_window=2)
@nc.batched(max_batch_size=4, wait_ms=50)
def wrong_length(xs):
    return xs[:1]


@app.function(scaledown_window=2, retries=nc.Retries(2, initial_delay=0.05))
def flaky(path):
    p = Path(path)
    n = int(p.read_text()) + 1 if p.exists() else 1
    p.write_text(str(n))
    if n < 3:
        raise ValueError(n)
    return n


@app.cls(scaledown_window=2)
class Model:
    tag: str = nc.parameter(default="m")

    @nc.enter()
    def load(self):
        log = os.environ.get("MODEL_LOG")
        if log:
            with open(log, "a") as f:
                f.write(f"{os.getpid()}\n")
        self.ready = True

    @nc.method()
    def predict(self, x):
        return f"{self.tag}:{x}:{os.getpid()}"


def _wait_for(check, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    raise AssertionError("timed out")


def test_calls_reuse_a_warm_container():
    first = pid_of.remote(1)
    second = pid_of.remote(2)
    assert first[0] == 1 and second[0] == 2
    assert first[1] == second[1]  # the same process served both
    assert first[1] != os.getpid()


def test_concurrent_inputs_share_one_container():
    start = time.monotonic()
    results = slow_pid.map(range(4))
    elapsed = time.monotonic() - start
    assert [x for x, _ in results] == [0, 1, 2, 3]
    assert len({p for _, p in results}) == 1
    assert elapsed < 0.5 * 4  # ran at the same time, not one after another


def test_batched_calls_take_lists():
    results = add_one.map([1, 2, 3, 4], [10, 10, 10, 10])
    assert [r for r, _ in results] == [11, 12, 13, 14]
    assert max(n for _, n in results) > 1  # at least some went in one batch
    with pytest.raises(ValueError, match="returned 1 results for"):
        wrong_length.map([1, 2])


def test_class_setup_runs_once_per_container(tmp_path, monkeypatch):
    log = tmp_path / "loads"
    monkeypatch.setenv("MODEL_LOG", str(log))
    model = Model(tag="t")
    outs = [model.predict.remote(i) for i in range(3)]
    assert [o.split(":")[1] for o in outs] == ["0", "1", "2"]
    assert len({o.split(":")[2] for o in outs}) == 1
    assert len(log.read_text().split()) == 1  # @enter ran once for three calls
    other = Model(tag="u").predict.remote(9)
    assert other.startswith("u:9:")  # other parameters: another container
    assert len(log.read_text().split()) == 2


def test_retries_in_a_pool(tmp_path):
    assert flaky.remote(str(tmp_path / "n")) == 3


def test_containers_scale_down_when_idle():
    pid_of.remote(1)
    pool = pool_for(pid_of)
    own = list(pool.own.values())
    assert own and own[0].call is not None
    call = own[0].call
    _wait_for(lambda: call.status().state is JobState.SUCCEEDED, timeout=30)
    assert call.get()["calls"] >= 1


def test_keep_warm_and_stop():
    f = app.function(scaledown_window=1)(lambda x: os.getpid())
    f.keep_warm(1)
    pool = pool_for(f)
    _wait_for(lambda: pool._read_alive())
    time.sleep(2.5)  # longer than the scaledown window: a kept container stays
    assert len(pool._read_alive()) == 1
    assert f.remote(0) != os.getpid()
    f.stop_containers()
    calls = [o.call for o in pool.own.values()]
    _wait_for(lambda: all(c.status().state.is_terminal for c in calls))


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_call_on_a_lost_container_goes_to_another():
    f = app.function(scaledown_window=5)(lambda seconds: (time.sleep(seconds), os.getpid())[1])
    f.remote(0)  # start a container
    pool = pool_for(f)
    (worker, record), = pool.own.items()
    call = f.spawn(3)
    time.sleep(0.5)
    os.killpg(int(record.call.handle.data["pid"]), signal.SIGKILL)  # the container dies holding the call
    pid = call.get(timeout=60)
    assert pid != os.getpid()
    assert len(pool.own) == 2


def test_pool_settings():
    s = PoolSettings.merge(None, min_containers=1, max_inputs=4, batch=(8, 10.0))
    assert s.capacity(2) == 2 * 4 * 8
    with pytest.raises(ValueError):
        PoolSettings.merge(None, max_inputs=0)
    with pytest.raises(ValueError):
        nc.batched(max_batch_size=0, wait_ms=1)

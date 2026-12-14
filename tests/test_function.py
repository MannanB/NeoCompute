import asyncio
import os
import threading
import time

import pytest

import neocompute as nc
from neocompute.core.job import FailureKind, JobState
from neocompute.core.resources import ComputeOffer
from neocompute.engine.scheduler import get_scheduler
from neocompute.providers import register_provider
from neocompute.providers.local import LocalProvider

app = nc.App("tests")


class CustomError(Exception):
    pass


@app.function(cpu=1, timeout=60)
def square(x):
    return x * x


@app.function()
def add(a, b=10):
    return a + b


@app.function()
def fail(message):
    raise CustomError(message)


@app.function()
def chatty():
    print("hello from the worker")
    return "done"


@app.function()
def crash():
    import signal

    os.kill(os.getpid(), signal.SIGKILL)


@app.function(timeout=1)
def too_slow():
    time.sleep(30)


@app.function()
def sleepy(seconds):
    time.sleep(seconds)
    return seconds


@app.function(env={"FOO": "bar"}, image=nc.Image.python().env({"BAZ": "qux"}))
def read_env():
    return os.environ.get("FOO"), os.environ.get("BAZ")


@app.function()
def unpicklable_result():
    return threading.Lock()


def test_remote_runs_in_a_separate_process():
    assert square.remote(7) == 49
    pid = app.function()(os.getpid).remote()
    assert pid != os.getpid()


def test_local_call_bypasses_provider():
    assert square(3) == 9
    assert square.local(4) == 16


def test_kwargs_and_closures():
    assert add.remote(1, b=2) == 3
    offset = 100

    @app.function()
    def shifted(x):
        return x + offset

    assert shifted.remote(1) == 101


def test_application_error_reraises_original_type():
    with pytest.raises(CustomError, match="nope") as info:
        fail.remote("nope")
    notes = "".join(getattr(info.value, "__notes__", []))
    assert "Remote traceback" in notes and "fail" in notes


def test_unpicklable_result_is_application_error():
    with pytest.raises(TypeError, match="pickle"):
        unpicklable_result.remote()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_crash_is_infrastructure_error(isolated_state):
    with pytest.raises(nc.InfrastructureError) as info:
        crash.remote()
    record = get_scheduler().store.get_job(info.value.job_id)
    assert record.failure is FailureKind.INFRASTRUCTURE


def test_timeout():
    with pytest.raises(nc.FunctionTimeoutError):
        too_slow.remote()


def test_spawn_get_logs_and_state():
    call = chatty.spawn()
    assert call.get(timeout=30) == "done"
    assert call.get() == "done"  # cached
    assert "hello from the worker" in call.logs()
    record = get_scheduler().store.get_job(call.job_id)
    assert record.state is JobState.SUCCEEDED and record.function == "tests.chatty"
    assert record.handle.job_id == call.job_id


def test_reattach_from_id():
    call = square.spawn(5)
    again = nc.FunctionCall.from_id(call.job_id)
    assert again.get(timeout=30) == 25
    with pytest.raises(nc.JobNotFoundError):
        nc.FunctionCall.from_id("job-unknown")


def test_get_timeout_does_not_stop_job():
    call = sleepy.spawn(1)
    with pytest.raises(TimeoutError):
        call.get(timeout=0.1)
    assert call.get(timeout=30) == 1


def test_cancel():
    call = sleepy.spawn(30)
    call.cancel()
    with pytest.raises(nc.JobCancelledError):
        call.get(timeout=10)
    assert get_scheduler().store.get_job(call.job_id).state is JobState.CANCELLED


def test_map_preserves_order():
    assert square.map(range(6)) == [0, 1, 4, 9, 16, 25]
    assert add.map([1, 2], [3, 4]) == [4, 6]


def test_map_return_exceptions():
    results = fail.map(["a", "b"], return_exceptions=True)
    assert [type(r) for r in results] == [CustomError, CustomError]
    with pytest.raises(CustomError):
        fail.map(["a"])


def test_env_from_function_and_image():
    assert read_env.remote() == ("bar", "qux")


def test_code_mount_is_snapshot(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "data.txt").write_text("v1")
    (src / "__pycache__").mkdir()
    image = nc.Image.python().add_local_dir(src, "/app/src")

    @app.function(image=image)
    def read_mount():
        time.sleep(0.5)
        root = nc.resolve_path("/app/src")
        return (root / "data.txt").read_text(), (root / "__pycache__").exists()

    call = read_mount.spawn()
    (src / "data.txt").write_text("v2")  # after submission: must not be seen
    assert call.get(timeout=30) == ("v1", False)


def test_volume_persists_between_calls():
    vol = nc.Volume("scratch")

    @app.function(volumes={"/data": vol})
    def bump():
        path = nc.resolve_path("/data/counter")
        n = int(path.read_text()) + 1 if path.exists() else 1
        path.write_text(str(n))
        return n

    assert [bump.remote() for _ in range(3)] == [1, 2, 3]


def test_gpu_requirement_rejected_without_gpu(monkeypatch):
    monkeypatch.setattr(LocalProvider, "_gpus", lambda self: [])

    @app.function(gpu=nc.GPU(count=1, min_vram=16))
    def train():
        return "trained"

    with pytest.raises(nc.NoEligibleOfferError, match="no GPU"):
        train.remote()


def test_missing_package_rejected():
    @app.function(image=nc.Image.python().pip_install("definitely-not-installed-pkg"))
    def uses_pkg():
        return 1

    with pytest.raises(nc.UnsupportedCapabilityError):
        uses_pkg.remote()


class UnknownCostProvider(LocalProvider):
    name = "unknown-cost"

    async def offers(self):
        (offer,) = await super().offers()
        return [ComputeOffer(**{**offer.model_dump(), "provider": self.name, "price_per_hour": None})]


def test_provider_selection_and_free_only():
    register_provider("unknown-cost", UnknownCostProvider)

    @app.function(provider="unknown-cost")
    def where():
        return "ran"

    with pytest.raises(nc.NoEligibleOfferError, match="cost unknown"):
        where.remote()

    nc.configure(free_only=False)
    call = where.spawn()
    assert call.get(timeout=30) == "ran"
    assert call.handle.provider == "unknown-cost"


def test_provider_from_global_and_app_config():
    register_provider("unknown-cost", UnknownCostProvider)
    nc.configure(provider="unknown-cost", free_only=False)
    assert square.spawn(2).handle.provider == "unknown-cost"

    pinned = nc.App("pinned", provider="local")
    f = pinned.function()(lambda: 1)
    assert f.spawn().handle.provider == "local"


def test_unknown_provider():
    nc.configure(provider="nope")
    with pytest.raises(nc.ConfigError, match="Unknown provider"):
        square.remote(1)


def test_async_api_and_sync_call_inside_event_loop():
    async def main():
        a = await square.remote_async(3)
        b = square.remote(4)  # blocking call from inside a running loop
        c = await square.map_async([5, 6])
        return a, b, c

    assert asyncio.run(main()) == (9, 16, [25, 36])

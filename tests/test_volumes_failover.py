"""Step 5: snapshot volumes, the single-writer rule, checkpoints and failover."""

from __future__ import annotations

import os
import time
import warnings

import pytest

import neocompute as nc
from neocompute.core.jobcontext import shared_storage
from neocompute.core.job import FailureKind
from neocompute.core.resources import ComputeOffer
from neocompute.core.scheduler import get_scheduler
from neocompute.providers import register_provider
from neocompute.providers.local import LocalProvider
from neocompute.runtime import context
from neocompute.storage.local import LocalStorage

app = nc.App("step5")


def remote_like(name: str, *, crash_first: bool = False) -> str:
    """A provider that runs locally but is treated as remote: no shared filesystem."""

    class Remote(LocalProvider):
        local_filesystem = False

        async def offers(self):
            return [ComputeOffer(provider=name, name="cpu", cpu=2, memory_gb=4, price_per_hour=0.0)]

        async def submit(self, workload, job_id, offer=None):
            if crash_first:
                workload = workload.model_copy(update={"env": {**workload.env, "STEP5_CRASH": "1"}})
            return await super().submit(workload, job_id, offer)

    Remote.name = name
    register_provider(name, Remote)
    return name


@pytest.fixture
def reachable_storage(monkeypatch):
    """Pretend the local storage directory is reachable from "remote" providers (they run here)."""
    monkeypatch.setattr(LocalStorage, "remote_accessible", True)


# Volumes


def test_volume_versions_and_client_access(tmp_path):
    vol = nc.Volume("data")

    @app.function(volumes={"/data": vol})
    def append(word):
        path = nc.resolve_path("/data/words.txt")
        text = path.read_text() if path.exists() else ""
        path.write_text(text + word + "\n")
        return path.read_text().split()

    assert vol.version() == 0
    assert append.remote("a") == ["a"]
    assert append.remote("b") == ["a", "b"]
    info = vol.info()
    assert info.version == 2 and info.writer and info.writer.startswith("job-")
    assert vol.history() == [1, 2]
    assert vol.files() == ["words.txt"]

    out = tmp_path / "out"
    assert vol.download(out) == 2
    assert (out / "words.txt").read_text() == "a\nb\n"
    assert vol.download(tmp_path / "old", version=1) == 1
    assert (tmp_path / "old" / "words.txt").read_text() == "a\n"

    src = tmp_path / "src"
    src.mkdir()
    (src / "words.txt").write_text("z\n")
    assert vol.upload(src) == 3
    assert append.remote("c") == ["z", "c"]
    assert [v.name for v in nc.list_volumes()] == ["data"]
    vol.delete()
    assert vol.version() == 0


def test_unchanged_and_read_only_volumes_are_not_committed():
    vol = nc.Volume("ro")

    @app.function(volumes={"/data": vol})
    def touch():
        nc.resolve_path("/data/x").write_text("1")

    @app.function(volumes={"/data": vol})
    def read_only_reader():
        return nc.resolve_path("/data/x").read_text()

    @app.function(volumes={"/data": vol.read_only()})
    def writes_anyway():
        nc.resolve_path("/data/x").write_text("2")

    touch.remote()
    assert vol.version() == 1
    assert read_only_reader.remote() == "1"
    assert vol.version() == 1  # nothing changed
    writes_anyway.remote()
    assert vol.version() == 1  # read-only: changes are dropped
    assert read_only_reader.remote() == "1"


def test_commit_inside_job_keeps_progress_after_a_failure():
    vol = nc.Volume("progress")

    @app.function(volumes={"/data": vol}, max_attempts=1)
    def work():
        nc.resolve_path("/data/step").write_text("1")
        assert nc.Volume("progress").commit() == 1
        assert nc.Volume("progress").commit() is None  # unchanged
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        work.remote()
    assert vol.version() == 1


def test_conflicting_write_is_rejected():
    vol = nc.Volume("shared")

    @app.function(volumes={"/data": vol}, max_attempts=1)
    def slow_write():
        nc.resolve_path("/data/f").write_text("job")
        time.sleep(1.0)

    call = slow_write.spawn()
    time.sleep(0.5)
    # Another machine writes the volume meanwhile (the local lease cannot see it).
    fs, root, _ = vol._location()
    context.commit_snapshot(fs, root, b"\x1f\x8b" + b"\0" * 20, 0, writer="elsewhere")
    with pytest.raises(nc.VolumeConflictError, match="version 1"):
        call.get(timeout=30)
    assert vol.info().writer == "elsewhere"


def test_one_writer_at_a_time_but_readers_in_parallel(tmp_path):
    vol = nc.Volume("lease")
    log = tmp_path / "log"
    log.mkdir()

    @app.function(volumes={"/data": vol})
    def write(tag):
        (log / f"{tag}.start").write_text(str(time.time()))
        time.sleep(0.8)
        nc.resolve_path(f"/data/{tag}").write_text(tag)
        (log / f"{tag}.end").write_text(str(time.time()))

    @app.function(volumes={"/data": vol.read_only()})
    def read(tag):
        (log / f"{tag}.start").write_text(str(time.time()))
        time.sleep(0.8)
        (log / f"{tag}.end").write_text(str(time.time()))

    def at(name):
        return float((log / name).read_text())

    first, second = write.spawn("w1"), write.spawn("w2")
    first.get(timeout=30), second.get(timeout=30)
    assert at("w2.start") >= at("w1.end")
    assert sorted(vol.files()) == ["w1", "w2"]

    readers = [read.spawn("r1"), read.spawn("r2")]
    for r in readers:
        r.get(timeout=30)
    assert at("r2.start") < at("r1.end")  # overlapped


def test_remote_provider_needs_reachable_storage():
    nc.configure(provider="auto", auto_providers=[remote_like("faraway")])

    @app.function(volumes={"/data": nc.Volume("v")})
    def f():
        return 1

    with pytest.raises(nc.UnsupportedCapabilityError, match="storage .* is on this machine"):
        f.remote()


def test_volume_on_remote_like_provider(reachable_storage):
    nc.configure(provider="auto", auto_providers=[remote_like("faraway")])
    vol = nc.Volume("remote")

    @app.function(volumes={"/data": vol})
    def f():
        path = nc.resolve_path("/data/n")
        n = int(path.read_text()) + 1 if path.exists() else 1
        path.write_text(str(n))
        return n

    assert [f.remote(), f.remote()] == [1, 2]
    assert vol.version() == 2


# Checkpoints and failover


@app.function()
def resumable(total):
    state = nc.checkpoint.load(default={"done": 0})
    resumed_from = state["done"]
    for i in range(state["done"], total):
        state["done"] = i + 1
        nc.checkpoint.save(state)
        if os.environ.get("STEP5_CRASH") and i == 1:
            os._exit(9)  # the machine "dies" mid-run
    return {
        "done": state["done"],
        "resumed_from": resumed_from,
        "attempt": nc.checkpoint.attempt(),
        "names": nc.checkpoint.names(),
    }


def test_failover_resumes_from_checkpoint_on_next_provider():
    nc.configure(provider="auto", auto_providers=[remote_like("flaky", crash_first=True), "local"])
    # "flaky" cannot reach local storage, so it has no checkpoints; it still runs and crashes.
    call = resumable.spawn(5)
    result = call.get(timeout=60)
    assert result == {"done": 5, "resumed_from": 0, "attempt": 2, "names": ["latest"]}
    attempts = get_scheduler().store.call_jobs(call.call_id)
    assert [(r.provider, r.attempt) for r in attempts] == [("flaky", 1), ("local", 2)]
    assert attempts[0].failure is FailureKind.INFRASTRUCTURE
    assert call.attempt == 2 and call.job_id == attempts[1].job_id


def test_failover_keeps_checkpoints_across_attempts(reachable_storage):
    nc.configure(provider="auto", auto_providers=[remote_like("flaky", crash_first=True), "local"], keep_checkpoints=True)
    call = resumable.spawn(5)
    result = call.get(timeout=60)
    # The first attempt saved done=1 and done=2, then crashed; the second resumed there.
    assert (result["done"], result["resumed_from"], result["attempt"]) == (5, 2, 2)
    first = get_scheduler().store.call_jobs(call.call_id)[0]
    assert first.provider == "flaky"
    storage = shared_storage(nc.get_config())
    assert storage.fs.exists(storage._path(f"checkpoints/{call.call_id}/latest.pkl"))


def test_checkpoints_deleted_after_success():
    @app.function()
    def saves():
        nc.checkpoint.save(1)
        return nc.checkpoint.load()

    call = saves.spawn()
    assert call.get(timeout=30) == 1
    storage = shared_storage(nc.get_config())
    assert not storage.fs.exists(storage._path(f"checkpoints/{call.call_id}"))


def test_no_failover_when_disabled_or_for_application_errors():
    nc.configure(provider="auto", auto_providers=[remote_like("flaky", crash_first=True), "local"], max_attempts=1)
    with pytest.raises(nc.InfrastructureError):
        resumable.remote(5)

    nc.configure(max_attempts=3)

    @app.function()
    def bad():
        raise ValueError("mine")

    call = bad.spawn()
    with pytest.raises(ValueError, match="mine"):
        call.get(timeout=30)
    assert len(get_scheduler().store.call_jobs(call.call_id)) == 1


def test_failover_gives_up_when_no_other_offer():
    nc.configure(provider="auto", auto_providers=[remote_like("flaky", crash_first=True)])
    with pytest.raises(nc.InfrastructureError) as info:
        resumable.remote(5)
    if hasattr(info.value, "add_note"):
        assert "No failover after attempt 1" in "".join(info.value.__notes__)


def test_reattach_by_call_id_continues_failover():
    nc.configure(provider="auto", auto_providers=[remote_like("flaky", crash_first=True), "local"])
    call = resumable.spawn(3)
    again = nc.FunctionCall.from_id(call.call_id)
    assert again.max_attempts == 3 and again._workload is not None
    assert again.get(timeout=60)["done"] == 3


def test_checkpoint_outside_job_is_a_noop():
    nc.checkpoint._warned = False
    with pytest.warns(RuntimeWarning, match="outside a neocompute job"):
        assert nc.checkpoint.save({"a": 1}) is False
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # warns only once
        assert nc.checkpoint.load(default="d") == "d"
    assert nc.checkpoint.attempt() == 1 and nc.checkpoint.call_id() is None

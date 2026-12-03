"""Volumes (source builds and writable volumes), checkpoints and failover."""

from __future__ import annotations

import asyncio
import os
import time
import warnings
from pathlib import Path

import pytest

import neocompute as nc
from neocompute.core import volumes as cv
from neocompute.core.job import FailureKind
from neocompute.core.resources import ComputeOffer, ResourceSpec
from neocompute.core.scheduler import get_scheduler
from neocompute.providers import register_provider
from neocompute.providers.local import LocalProvider
from neocompute.runtime import volumes as rv
from neocompute.storage.local import LocalStorage

app = nc.App("volumes")


def remote_like(name: str, *, crash_first: bool = False, with_store: Path | None = None) -> str:
    """A provider that runs locally but is treated as remote: no shared filesystem, no store unless given."""

    class Remote(LocalProvider):
        local_filesystem = False

        async def offers(self):
            return [ComputeOffer(provider=name, name="cpu", cpu=2, memory_gb=4, price_per_hour=0.0)]

        async def store(self):
            if with_store is None:
                return None
            from neocompute.providers.base import ProviderStore

            return ProviderStore(url=str(with_store), local=True, client_url=str(with_store))

        async def submit(self, workload, job_id, offer=None):
            if crash_first:
                workload = workload.model_copy(update={"env": {**workload.env, "STEP5_CRASH": "1"}})
            return await super().submit(workload, job_id, offer)

    Remote.name = name
    register_provider(name, Remote)
    return name


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home storage that "remote" providers can reach (they run on this machine)."""
    monkeypatch.setattr(LocalStorage, "remote_accessible", True)
    path = tmp_path / "home"
    nc.configure(home=str(path))
    return path


def counter(path: Path) -> int:
    return int(path.read_text()) if path.exists() else 0


# Writable volumes


def test_writable_volume_without_home_lives_on_the_provider(tmp_path):
    vol = nc.Volume("data")

    @app.function(volumes={"/data": vol})
    def append(word):
        path = nc.resolve_path("/data/words.txt")
        text = path.read_text() if path.exists() else ""
        path.write_bytes((text + word + "\n").encode())  # bytes: Windows text mode would write \r\n
        return path.read_text().split()

    assert vol.ls() == []
    assert append.remote("a") == ["a"]
    assert append.remote("b") == ["a", "b"]
    assert vol.ls() == ["words.txt"]
    info = vol.info()
    assert (info.files, info.bytes) == (1, 4) and info.updated_at is not None

    out = tmp_path / "out"
    assert vol.download(out) == 1 and (out / "words.txt").read_text() == "a\nb\n"
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "x.txt").write_text("x")
    assert vol.upload(src, "extra") == 1
    assert vol.ls() == ["extra/sub/x.txt", "words.txt"]
    vol.remove("extra/sub/x.txt")
    assert vol.ls("extra") == []
    assert [v.name for v in nc.list_volumes()] == ["data"]
    vol.delete()
    assert vol.ls() == []


def test_concurrent_writers_keep_each_others_files():
    vol = nc.Volume("shared")

    @app.function(volumes={"/data": vol})
    def write(tag):
        time.sleep(0.5)  # both jobs mount the same empty volume
        nc.resolve_path(f"/data/{tag}").write_text(tag)
        nc.resolve_path("/data/last").write_text(tag)

    calls = [write.spawn("w1"), write.spawn("w2")]
    for call in calls:
        call.get(timeout=30)
    assert vol.ls() == ["last", "w1", "w2"]  # neither commit undid the other
    out = vol.download(Path(nc.get_config().state_dir) / "out")
    assert out == 3


def test_changes_are_kept_when_the_function_fails():
    vol = nc.Volume("progress")

    @app.function(volumes={"/data": vol}, max_attempts=1)
    def work():
        nc.resolve_path("/data/step1").write_text("1")
        assert nc.Volume("progress").commit() is True
        assert nc.Volume("progress").commit() is False  # unchanged
        nc.resolve_path("/data/step2").write_text("2")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        work.remote()
    assert vol.ls() == ["step1", "step2"]  # committed at the end anyway, as on container shutdown


def test_background_commits_survive_a_crash(monkeypatch):
    monkeypatch.setenv(rv.ENV_COMMIT_INTERVAL, "0.2")
    vol = nc.Volume("crashy")

    @app.function(volumes={"/data": vol}, max_attempts=1)
    def work():
        nc.resolve_path("/data/saved").write_text("yes")
        time.sleep(1.5)
        os._exit(9)

    with pytest.raises(nc.InfrastructureError):
        work.remote()
    assert vol.ls() == ["saved"]


def test_reload_sees_other_writers(tmp_path):
    vol = nc.Volume("live")
    flag = tmp_path / "go"

    @app.function(volumes={"/data": vol})
    def wait_for_file():
        flag.write_text("mounted")
        for _ in range(100):
            nc.Volume("live").reload()
            if nc.resolve_path("/data/news").exists():
                return nc.resolve_path("/data/news").read_text()
            time.sleep(0.1)
        return None

    call = wait_for_file.spawn()
    for _ in range(100):
        if flag.exists():
            break
        time.sleep(0.1)
    news = tmp_path / "news"
    news.write_text("hello")
    vol.upload(news)
    assert call.get(timeout=30) == "hello"


def test_writable_volume_needs_a_home_or_a_store():
    nc.configure(provider="auto", auto_providers=[remote_like("faraway")])

    @app.function(volumes={"/data": nc.Volume("v")})
    def f():
        return 1

    with pytest.raises(nc.UnsupportedCapabilityError, match="cannot keep writable volume 'v'.*no home storage"):
        f.remote()


def test_writable_volume_in_home_is_shared_by_providers(home):
    vol = nc.Volume("shared-home")

    @app.function(volumes={"/data": vol})
    def bump():
        path = nc.resolve_path("/data/n")
        n = int(path.read_text()) + 1 if path.exists() else 1
        path.write_text(str(n))
        return n

    nc.configure(provider="auto", auto_providers=[remote_like("faraway")])
    assert bump.remote() == 1
    nc.configure(provider="local", auto_providers=None)
    assert bump.remote() == 2
    assert (home / "volumes" / "shared-home" / "log").is_dir() and vol.ls() == ["n"]


def test_volume_log_compaction_keeps_state(tmp_path):
    fs, root = rv.fs_for(str(tmp_path / "vol"))
    log = rv.VolumeLog(fs, root)
    src = tmp_path / "f"
    for i in range(rv.COMPACT_AFTER + 3):
        src.write_text(str(i))
        log.write_tree(src)
    log.remove(["f"])
    (tmp_path / "g").write_text("g")
    log.write_tree(tmp_path / "g")
    files, pending = log.state()
    assert list(files) == ["g"] and len(pending) < rv.COMPACT_AFTER
    assert log._names(rv.SNAPSHOTS)


# Source volumes


def test_function_source_is_built_once_per_provider(tmp_path):
    builds = tmp_path / "builds"

    def make(dest):
        builds.write_text(str(counter(builds) + 1))
        (dest / "table.txt").write_text("1,2,3")

    vol = nc.Volume("table", source=make)

    @app.function(volumes={"/data": vol})
    def read():
        return nc.resolve_path("/data/table.txt").read_text()

    assert read.remote() == "1,2,3" and read.remote() == "1,2,3"
    assert counter(builds) == 1  # the local provider kept the build
    assert vol.ls() == ["table.txt"] and counter(builds) == 2  # ls builds on this machine
    with pytest.raises(TypeError, match="built from its source"):
        vol.upload(tmp_path)


def test_provider_without_store_rebuilds_every_job(tmp_path):
    builds = tmp_path / "builds"

    def make(dest):
        builds.write_text(str(counter(builds) + 1))
        (dest / "x").write_text("x")

    nc.configure(provider="auto", auto_providers=[remote_like("nostore")])

    @app.function(volumes={"/data": nc.Volume("x", source=make)})
    def read():
        return nc.resolve_path("/data/x").read_text()

    assert read.remote() == "x" and read.remote() == "x"
    assert counter(builds) == 2


def test_local_data_follows_its_contents(tmp_path):
    data = tmp_path / "labels"
    data.mkdir()
    (data / "a.txt").write_text("v1")
    vol = nc.Volume("labels", source=data)

    @app.function(volumes={"/labels": vol})
    def read():
        return nc.resolve_path("/labels/a.txt").read_text()

    assert read.remote() == "v1"
    (data / "a.txt").write_text("v2")  # new contents, new build
    assert read.remote() == "v2"
    store = cv.local_store_dir(nc.get_config()) / "sources"
    assert len([p for p in store.iterdir() if not p.name.startswith(".")]) == 2


def test_local_data_inline_or_through_home(tmp_path, monkeypatch):
    data = tmp_path / "small"
    data.mkdir()
    (data / "f").write_text("inline")
    nc.configure(provider="auto", auto_providers=[remote_like("nostore")])

    @app.function(volumes={"/d": nc.Volume("small", source=data)})
    def read():
        return nc.resolve_path("/d/f").read_text()

    assert read.remote() == "inline"  # no store, no home: sent in the bundle
    monkeypatch.setattr(cv, "INLINE_LIMIT", 10)
    (data / "f").write_text("too big to send inline")
    with pytest.raises(nc.UnsupportedCapabilityError, match="set Config.home"):
        read.remote()
    monkeypatch.setattr(LocalStorage, "remote_accessible", True)
    nc.configure(home=str(tmp_path / "home"))
    assert read.remote() == "too big to send inline"  # shipped through the home
    assert list((tmp_path / "home" / "sources").iterdir())


def test_build_function_errors_are_application_errors():
    def broken(dest):
        raise ValueError("bad data")

    @app.function(volumes={"/d": nc.Volume("broken", source=broken)})
    def f():
        return 1

    call = f.spawn()
    with pytest.raises(ValueError, match="bad data"):
        call.get(timeout=30)
    assert len(get_scheduler().store.call_jobs(call.call_id)) == 1  # not retried elsewhere


def test_providers_that_keep_the_volume_come_first(tmp_path):
    first = remote_like("first", with_store=tmp_path / "s1")
    second = remote_like("second", with_store=tmp_path / "s2")
    nc.configure(provider="auto", auto_providers=[first, second])
    scheduler = get_scheduler()
    spec = ResourceSpec()
    plan = asyncio.run(scheduler.plan(spec, volumes=["k"]))
    assert [c.provider.name for c in plan.candidates] == ["first", "second"]
    scheduler.store.record_volume_copies(["k"], "second")
    plan = asyncio.run(scheduler.plan(spec, volumes=["k"]))
    assert [c.provider.name for c in plan.candidates] == ["second", "first"]


def test_successful_calls_record_where_volumes_are_kept(tmp_path):
    def make(dest):
        (dest / "x").write_text("x")

    vol = nc.Volume("kept", source=make)

    @app.function(volumes={"/d": vol})
    def f():
        return 1

    f.remote()
    key = vol._mount("/d").key
    assert get_scheduler().store.volume_copies([key]) == {key: {"local"}}


def test_sources_parse_and_pin():
    assert cv.parse_source("hf://datasets/org/chat@abc") == {
        "kind": "hf", "repo": "org/chat", "repo_type": "dataset", "revision": "abc"
    }
    assert cv.parse_source("hf://meta/llama")["repo_type"] == "model"
    assert cv.parse_source("hf://buckets/me/b/data") == {"kind": "url", "url": "hf://buckets/me/b/data"}
    assert cv.parse_source("https://x.org/a.csv")["kind"] == "url"
    with pytest.raises(FileNotFoundError):
        cv.parse_source("./does-not-exist")
    with pytest.raises(ValueError):
        cv.parse_source("hf://too/many/parts")
    sha = "a" * 40
    spec = cv.parse_source(f"hf://org/m@{sha}")
    pinned, key, _ = cv.resolve(spec, None, nc.get_config())
    assert pinned["revision"] == sha and key == cv.resolve(spec, None, nc.get_config())[1]
    assert cv.url_requirements("s3://b/k") == ["fsspec", "s3fs"]


def test_url_source(tmp_path):
    src = tmp_path / "remote"
    src.mkdir()
    (src / "one.csv").write_text("1")
    vol = nc.Volume("from-url", source=src.as_uri())

    @app.function(volumes={"/d": vol})
    def f():
        return sorted(p.name for p in nc.resolve_path("/d").iterdir())

    assert f.remote() == ["one.csv"]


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
    # "flaky" has no home and no store, so no checkpoints; it still runs and crashes.
    call = resumable.spawn(5)
    result = call.get(timeout=60)
    assert result == {"done": 5, "resumed_from": 0, "attempt": 2, "names": ["latest"]}
    attempts = get_scheduler().store.call_jobs(call.call_id)
    assert [(r.provider, r.attempt) for r in attempts] == [("flaky", 1), ("local", 2)]
    assert attempts[0].failure is FailureKind.INFRASTRUCTURE
    assert call.attempt == 2 and call.job_id == attempts[1].job_id


def test_failover_keeps_checkpoints_across_attempts(home):
    nc.configure(provider="auto", auto_providers=[remote_like("flaky", crash_first=True), "local"], keep_checkpoints=True)
    call = resumable.spawn(5)
    result = call.get(timeout=60)
    # The first attempt saved done=1 and done=2, then crashed; the second resumed there.
    assert (result["done"], result["resumed_from"], result["attempt"]) == (5, 2, 2)
    first = get_scheduler().store.call_jobs(call.call_id)[0]
    assert first.provider == "flaky"
    assert (home / "checkpoints" / call.call_id / "latest.pkl").exists()


def test_checkpoints_deleted_after_success():
    @app.function()
    def saves():
        nc.checkpoint.save(1)
        return nc.checkpoint.load()

    call = saves.spawn()
    assert call.get(timeout=30) == 1
    assert not (cv.local_store_dir(nc.get_config()) / "checkpoints" / call.call_id).exists()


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

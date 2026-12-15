"""Writable volumes kept in a provider's own storage (``Volume(on=...)``), and the modal:// filesystem.

A fake ``modal`` module stands in for the SDK: nothing here reaches a real Modal account.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import json
import sys
import types
from pathlib import Path

import fsspec
import pytest

import neocompute as nc
from neocompute.config import get_config
from neocompute.core.resources import ResourceSpec
from neocompute.core.workload import ImageSpec, VolumeMount, Workload
from neocompute.engine import jobcontext
from neocompute.engine.scheduler import get_scheduler
from neocompute.errors import UnsupportedCapabilityError
from neocompute.runtime import volumes as rv
from neocompute.runtime.context import CONTEXT_FILE

from test_volumes_failover import remote_like

app = nc.App("provider-volumes")


# A fake modal SDK: Volume.from_name, listdir, read_file_into_fileobj, batch_upload, remove_file


class NotFoundError(Exception):
    pass


class FileEntryType(enum.IntEnum):  # as in modal.volume: str() gives the number
    FILE = 1
    DIRECTORY = 2


class _Entry:
    def __init__(self, path: str, kind: str, size: int = 0) -> None:
        self.path, self.type, self.size = path, FileEntryType[kind], size


class _Batch:
    def __init__(self, volume: FakeVolume) -> None:
        self.volume = volume

    def put_file(self, source, remote: str) -> None:
        data = source.read() if hasattr(source, "read") else Path(source).read_bytes()
        self.volume.files[remote.strip("/")] = data


class FakeVolume:
    volumes: dict[str, FakeVolume] = {}
    calls: list[tuple[str, dict]] = []

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    @classmethod
    def from_name(cls, name, **kwargs):
        cls.calls.append((name, kwargs))
        return cls.volumes.setdefault(name, cls())

    def listdir(self, path, recursive=False):
        prefix = path.strip("/")
        if prefix in self.files:
            return [_Entry(prefix, "FILE", len(self.files[prefix]))]
        below = {p: d for p, d in self.files.items() if not prefix or p.startswith(prefix + "/")}
        if not below and prefix:
            raise NotFoundError(f"No such file or directory: {path}")
        seen: dict[str, _Entry] = {}
        for p, data in below.items():
            rest = p[len(prefix) + 1 :] if prefix else p
            head = rest.split("/", 1)[0]
            full = f"{prefix}/{head}" if prefix else head
            seen[full] = _Entry(full, "FILE", len(data)) if "/" not in rest else _Entry(full, "DIRECTORY")
        return list(seen.values())

    def read_file_into_fileobj(self, path, fileobj):
        try:
            fileobj.write(self.files[path.strip("/")])
        except KeyError:
            raise NotFoundError(path) from None

    @contextlib.contextmanager
    def batch_upload(self, force=False):
        yield _Batch(self)

    def remove_file(self, path, recursive=False):
        prefix = path.strip("/")
        doomed = [p for p in self.files if p == prefix or (recursive and p.startswith(prefix + "/"))]
        if not doomed:
            raise NotFoundError(path)
        for p in doomed:
            del self.files[p]


@pytest.fixture
def fake_modal(monkeypatch):
    module = types.ModuleType("modal")
    module.Volume = FakeVolume
    exception = types.ModuleType("modal.exception")
    exception.NotFoundError = NotFoundError
    module.exception = exception
    monkeypatch.setitem(sys.modules, "modal", module)
    monkeypatch.setitem(sys.modules, "modal.exception", exception)
    monkeypatch.setattr(FakeVolume, "volumes", {})
    monkeypatch.setattr(FakeVolume, "calls", [])
    fsspec.filesystem("modal").clear_instance_cache()
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-test")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-test")
    yield FakeVolume
    fsspec.filesystem("modal").clear_instance_cache()


# The modal:// filesystem


def test_modal_filesystem_reads_and_writes_files(fake_modal):
    fs, root = fsspec.core.url_to_fs("modal://vol/base")
    assert root == "vol/base"
    fs.pipe_file("vol/base/a/one.txt", b"1")
    fs.pipe_file("vol/base/a/two.txt", b"22")
    fs.pipe_file("vol/base/b.txt", b"b")
    assert fake_modal.volumes["vol"].files == {"base/a/one.txt": b"1", "base/a/two.txt": b"22", "base/b.txt": b"b"}
    assert fake_modal.calls[0][1]["create_if_missing"] is True

    assert fs.cat_file("vol/base/a/two.txt") == b"22"
    assert sorted(fs.ls("vol/base", detail=False)) == ["vol/base/a", "vol/base/b.txt"]
    assert sorted(fs.find("vol/base")) == ["vol/base/a/one.txt", "vol/base/a/two.txt", "vol/base/b.txt"]
    assert fs.exists("vol/base/b.txt") and fs.isdir("vol/base/a") and not fs.exists("vol/base/nope")
    with pytest.raises(FileNotFoundError):
        fs.cat_file("vol/base/nope")
    with pytest.raises(FileNotFoundError):
        fs.ls("vol/missing")

    with fs.open("vol/base/c.txt", "wb") as f:
        f.write(b"written")
    with fs.open("vol/base/c.txt", "rb") as f:
        assert f.read() == b"written"

    fs.rm("vol/base/a", recursive=True)
    fs.rm_file("vol/base/b.txt")
    assert fs.find("vol/base") == ["vol/base/c.txt"]


def test_modal_filesystem_passes_the_environment(fake_modal):
    fs, _ = fsspec.core.url_to_fs("modal://envvol", environment_name="dev")
    fs.pipe_file("envvol/x", b"x")
    assert fake_modal.calls[-1] == ("envvol", {"create_if_missing": True, "environment_name": "dev"})


def test_volume_log_works_on_a_modal_volume(fake_modal, tmp_path):
    fs, root = fsspec.core.url_to_fs("modal://logvol/volumes/data")
    log = rv.VolumeLog(fs, root)
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f.txt").write_text("hello")
    assert log.write_tree(src) == 1
    log.remove(["nothing"])
    dest = tmp_path / "dest"
    assert log.read_tree(dest) == 1
    assert (dest / "sub" / "f.txt").read_text() == "hello"


def test_the_home_can_be_a_modal_volume(fake_modal):
    from neocompute.storage import open_storage
    from neocompute.storage.modal import ModalStorage

    storage = open_storage("modal://my-home/nc")
    assert isinstance(storage, ModalStorage) and storage.owner == "modal"
    asyncio.run(storage.put("x/y.json", b"{}"))
    assert asyncio.run(storage.get("x/y.json")) == b"{}"
    assert asyncio.run(storage.list("x")) == ["x/y.json"]
    assert storage.remote_requirements() == ["fsspec", "modal"]
    assert storage.remote_secrets() == {"MODAL_TOKEN_ID": "ak-test", "MODAL_TOKEN_SECRET": "as-test"}
    assert storage.remote_secrets_for("modal") == {}  # Modal's own containers need no login
    assert storage.reachable_from("runpod") is None


# Volume(on=...)


def test_volume_on_modal_from_this_machine(fake_modal, tmp_path):
    vol = nc.Volume("ckpts", on="modal")
    assert vol.location == "modal"
    src = tmp_path / "w.bin"
    src.write_bytes(b"weights")
    assert vol.upload(src) == 1
    assert vol.ls() == ["w.bin"]
    assert vol.info().url == "modal://neocompute-volumes/volumes/ckpts"
    assert any(p.startswith("volumes/ckpts/blobs/") for p in fake_modal.volumes["neocompute-volumes"].files)
    assert [v.name for v in nc.list_volumes(on="modal")] == ["ckpts"]
    assert nc.list_volumes() == []  # not in the home
    assert nc.Volume("ckpts").ls() == []
    out = tmp_path / "out"
    assert vol.download(out) == 1 and (out / "w.bin").read_bytes() == b"weights"
    vol.delete()
    assert nc.list_volumes(on="modal") == []


def test_config_default_and_home_override(fake_modal):
    nc.configure(volumes_on="modal")
    assert nc.Volume("a").location == "modal"
    assert nc.Volume("a", on="home").location == "home"
    assert nc.Volume("a", source="hf://org/model").location is None
    assert nc.Volume("a")._mount("/a").on == "modal"
    with pytest.raises(ValueError, match="writable"):
        nc.Volume("a", source="hf://org/model", on="modal")


def test_owners():
    assert jobcontext.volume_owner(None) is None
    assert jobcontext.volume_owner("home") is None
    assert jobcontext.volume_owner("modal") == "modal"
    assert jobcontext.volume_owner("modal://v/x") == "modal"
    assert jobcontext.volume_owner("hf://buckets/me/b") == "huggingface"
    assert jobcontext.volume_owner("gs://b/x") == "gcp"
    assert jobcontext.volume_owner("s3://b/x") is None
    assert jobcontext.volume_owner("/some/dir") == "local"


class _Stub:
    local_filesystem = False

    def __init__(self, name: str) -> None:
        self.name = name

    async def store(self):
        return None


def _attach(provider, volumes):
    workload = Workload(name="f", command=["true"], image=ImageSpec(), resources=ResourceSpec(), volumes=volumes)
    attached = asyncio.run(
        jobcontext.attach(workload, provider=provider, config=get_config(), call_id="c", job_id="j", attempt=1)
    )
    return attached, json.loads(attached.inputs[CONTEXT_FILE])


def test_jobs_elsewhere_get_the_owner_login(fake_modal, remote_home):
    mount = VolumeMount(name="ckpts", target="/ckpts", on="modal")
    attached, spec = _attach(_Stub("runpod"), [mount, VolumeMount(name="plain", target="/plain")])
    by_name = {v["name"]: v for v in spec["volumes"]}
    assert by_name["ckpts"]["url"] == "modal://neocompute-volumes/volumes/ckpts"
    assert by_name["plain"]["url"].startswith(Path(remote_home).as_uri())
    assert attached.secrets["MODAL_TOKEN_ID"] == "ak-test"
    assert "modal" in attached.image.pip_packages


def test_jobs_on_the_owner_need_no_login(fake_modal, remote_home):
    attached, spec = _attach(_Stub("modal"), [VolumeMount(name="ckpts", target="/ckpts", on="modal")])
    assert spec["volumes"][0]["url"].startswith("modal://")
    assert "MODAL_TOKEN_ID" not in attached.secrets


def test_unreachable_volume_storage_is_refused(fake_modal, remote_home, monkeypatch, tmp_path):
    monkeypatch.delenv("MODAL_TOKEN_ID")
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(tmp_path / "none.toml"))
    with pytest.raises(UnsupportedCapabilityError, match="Modal login"):
        _attach(_Stub("runpod"), [VolumeMount(name="ckpts", target="/ckpts", on="modal")])


def test_the_volume_owner_ranks_first(tmp_path, remote_home):
    first = remote_like("first")
    second = remote_like("second")
    nc.configure(provider="auto", auto_providers=[first, second])
    scheduler = get_scheduler()
    plan = asyncio.run(scheduler.plan(ResourceSpec()))
    assert [c.provider.name for c in plan.candidates] == ["first", "second"]
    plan = asyncio.run(scheduler.plan(ResourceSpec(), owners=["second"]))
    assert [c.provider.name for c in plan.candidates] == ["second", "first"]


def test_a_volume_kept_elsewhere_end_to_end(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    vol = nc.Volume("notes", on=str(elsewhere))

    @app.function(volumes={"/notes": vol})
    def write(word):
        path = nc.resolve_path("/notes/n.txt")
        path.write_bytes(((path.read_text() if path.exists() else "") + word).encode())
        return path.read_text()

    assert write.remote("a") == "a"
    assert write.remote("b") == "ab"
    assert (elsewhere / "volumes" / "notes" / "log").is_dir()
    assert vol.ls() == ["n.txt"]
    assert nc.Volume("notes").ls() == []  # the home's "notes" is another volume
    assert [v.name for v in nc.list_volumes(on=str(elsewhere))] == ["notes"]

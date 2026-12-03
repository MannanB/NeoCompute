"""Volumes inside a job, and the storage formats they use. Standard library and fsspec only.

Two kinds of volume:

**Source volumes** are built from a source (a Hugging Face repo, a URL, a
local directory shipped by the client, or a function) and are read-only.
A provider that has its own storage (a "store") keeps each build under
``sources/<key>/``::

    sources/<key>/files/...       the volume's files, as a plain tree
    sources/<key>/READY.json      written last; the build is complete

A job reuses a ready build and otherwise builds the volume itself, then
publishes it to the store for the next job. ``key`` is a hash of the pinned
source, so a changed source is a different build.

**Writable volumes** live in your home storage (or, without one, in the
provider's store), as content-addressed blobs and a log of commits::

    volumes/<name>/blobs/ab/abcdef...          file contents, by sha256
    volumes/<name>/log/<time>-<id>.json        {"changes": {path: entry | null}}
    volumes/<name>/snapshots/<time>-<id>.json  {"covers": [log names], "files": {path: entry}}

The volume's state is the newest snapshot plus every log entry it does not
cover, applied in name (time) order. A commit only appends a log entry
naming the files that container changed, so concurrent writers never undo
each other's work: for the same file, the later commit wins. No
compare-and-swap is needed, which suits every object store.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

BLOBS, LOG, SNAPSHOTS = "blobs", "log", "snapshots"
FILES, READY = "files", "READY.json"
COMPACT_AFTER = 64  # log entries not covered by a snapshot before a commit writes a new one
_GRACE_NS = 3600 * 10**9  # covered log entries and old snapshots are deleted only after this
ENV_COMMIT_INTERVAL = "NEOCOMPUTE_VOLUME_COMMIT_INTERVAL"
DEFAULT_COMMIT_INTERVAL = 30.0


def fs_for(url: str, options: dict[str, Any] | None = None) -> tuple[Any, str]:
    import fsspec

    return fsspec.core.url_to_fs(url, **(options or {}))


def _is_local(fs: Any) -> bool:
    protocol = fs.protocol if isinstance(fs.protocol, str) else fs.protocol[0]
    return protocol in ("file", "local")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def walk_files(root: Path) -> list[tuple[str, Path]]:
    """(relative posix path, path) of regular files under ``root``, sorted; symlinks are skipped."""
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        base = Path(dirpath)
        for name in sorted(filenames):
            path = base / name
            if path.is_symlink() or not path.is_file():
                continue
            found.append((path.relative_to(root).as_posix(), path))
    return found


def _safe_dest(root: Path, relative: str) -> Path:
    dest = (root / relative).resolve()
    if not dest.is_relative_to(root.resolve()):
        raise ValueError(f"Path escapes the volume: {relative!r}")
    return dest


def _mode(path: Path) -> int:
    if os.name == "nt":  # no executable bit (os.access says every file is executable)
        return 0o644
    return 0o755 if os.access(path, os.X_OK) else 0o644


# Plain trees (source builds)


def download_tree(fs: Any, root: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        paths = fs.find(root)
    except FileNotFoundError:
        return
    prefix = root.rstrip("/") + "/"
    for path in paths:
        relative = path[len(prefix) :] if path.startswith(prefix) else PurePosixPath(path).name
        target = _safe_dest(dest, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        fs.get_file(path, str(target))


def upload_tree(src: Path, fs: Any, root: str) -> None:
    for relative, path in walk_files(src):
        fs.makedirs(f"{root}/{PurePosixPath(relative).parent}".rstrip("/."), exist_ok=True)
        fs.put_file(str(path), f"{root}/{relative}")


def build_ready(fs: Any, build_root: str) -> dict[str, Any] | None:
    try:
        return json.loads(fs.cat_file(f"{build_root}/{READY}"))
    except FileNotFoundError:
        return None


def publish_build(src: Path, fs: Any, build_root: str, info: dict[str, Any]) -> None:
    """Store a finished build at ``build_root``. On a local filesystem the move is atomic."""
    files = walk_files(src)
    info = {**info, "files": len(files), "bytes": sum(p.stat().st_size for _, p in files), "built_at": time.time()}
    if _is_local(fs):
        final = Path(build_root)
        if (final / READY).exists():
            return
        tmp = final.parent / f".{final.name}.tmp-{uuid.uuid4().hex[:8]}"
        (tmp / FILES).parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, tmp / FILES, symlinks=False)
        (tmp / READY).write_text(json.dumps(info), encoding="utf-8")
        try:
            os.rename(tmp, final)
        except OSError:  # someone else published it first
            shutil.rmtree(tmp, ignore_errors=True)
        return
    upload_tree(src, fs, f"{build_root}/{FILES}")
    fs.pipe_file(f"{build_root}/{READY}", json.dumps(info).encode())


def pack_tree(src: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if src.is_file():
            tar.add(str(src), arcname=src.name)
        else:
            for relative, path in walk_files(src):
                tar.add(str(path), arcname=relative)
    return buf.getvalue()


def unpack_tree(data: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:
            for member in tar.getmembers():
                if member.issym() or member.islnk():
                    raise ValueError(f"Links are not allowed in a volume archive: {member.name!r}")
                _safe_dest(dest, member.name)
            tar.extractall(dest)


# Building a source


def build_source(source: dict[str, Any], dest: Path, job_dir: Path | None = None) -> None:
    """Materialize ``source`` (as described by the client) into ``dest``."""
    dest.mkdir(parents=True, exist_ok=True)
    kind = source["kind"]
    if kind == "hf":
        from huggingface_hub import snapshot_download

        snapshot_download(
            repo_id=source["repo"],
            repo_type=source["repo_type"],
            revision=source.get("revision"),
            local_dir=str(dest),
            token=os.environ.get("HF_TOKEN") or None,
        )
        shutil.rmtree(dest / ".cache", ignore_errors=True)  # download metadata, not data
    elif kind == "url":
        fs, root = fs_for(source["url"], source.get("options"))
        if fs.isdir(root):
            download_tree(fs, root, dest)
        else:
            fs.get_file(root, str(dest / PurePosixPath(root).name))
    elif kind == "local":
        if source.get("inline"):
            if job_dir is None:
                raise ValueError("an inline local source needs the job directory")
            unpack_tree((job_dir / source["inline"]).read_bytes(), dest)
        else:
            fs, root = fs_for(source["from"]["url"], source["from"].get("options"))
            download_tree(fs, f"{root}/{FILES}", dest)
    elif kind == "fn":
        from neocompute.runtime import serialization

        if job_dir is None:
            raise ValueError("a function source needs the job directory")
        fn = serialization.loads((job_dir / source["payload"]).read_bytes())
        fn(dest)
    else:
        raise ValueError(f"Unknown volume source kind {kind!r}")


class SourceBuildError(Exception):
    """The source function raised: an application error, not retried elsewhere."""


def _build(spec: dict[str, Any], dest: Path, job_dir: Path) -> float:
    started = time.monotonic()
    try:
        build_source(spec["source"], dest, job_dir)
    except Exception as exc:
        if spec["source"]["kind"] == "fn":
            raise SourceBuildError(f"building volume {spec['name']!r} failed: {type(exc).__name__}: {exc}") from exc
        raise
    return time.monotonic() - started


def mount_source(spec: dict[str, Any], dest: Path, job_dir: Path) -> Path:
    """Make the source volume available; returns the directory holding its files.

    With a store: reuse a ready build (in place if the store is a path on
    this machine), or build and keep it there. Without: build into ``dest``.
    """
    store = spec.get("store")
    if not store:
        _build(spec, dest, job_dir)
        return dest
    fs, store_root = fs_for(store["url"], store.get("options"))
    build_root = f"{store_root.rstrip('/')}/sources/{spec['key']}"
    describe = {"source": spec.get("describe")}
    if store.get("local"):
        final = Path(build_root)
        if not (final / READY).exists():
            tmp = final.parent / f".{final.name}.tmp-{uuid.uuid4().hex[:8]}"
            seconds = _build(spec, tmp / FILES, job_dir)
            files = walk_files(tmp / FILES)
            info = {**describe, "seconds": seconds, "files": len(files), "built_at": time.time(),
                    "bytes": sum(p.stat().st_size for _, p in files)}  # fmt: skip
            (tmp / READY).write_text(json.dumps(info), encoding="utf-8")
            try:
                os.rename(tmp, final)
            except OSError:  # another job finished the same build first
                shutil.rmtree(tmp, ignore_errors=True)
        return final / FILES
    if build_ready(fs, build_root) is not None:
        download_tree(fs, f"{build_root}/{FILES}", dest)
        return dest
    seconds = _build(spec, dest, job_dir)
    try:
        publish_build(dest, fs, build_root, {**describe, "seconds": seconds})
    except Exception as exc:  # the job can still run; the next one rebuilds
        print(f"[neocompute] could not keep volume {spec['name']} in the provider's storage: {exc}", flush=True)
    return dest


# Writable volumes


_last_stamp = 0
_stamp_lock = threading.Lock()


def _entry_name() -> str:
    """Log entry names sort by time. Strictly increasing within a process, so one job's commits
    keep their order even where the clock is coarse (about 15 ms on Windows before Python 3.13)."""
    global _last_stamp
    with _stamp_lock:
        _last_stamp = max(time.time_ns(), _last_stamp + 1)
        stamp = _last_stamp
    return f"{stamp:020d}-{uuid.uuid4().hex[:12]}.json"


class VolumeLog:
    """A writable volume in storage: blobs, a commit log and snapshots."""

    def __init__(self, fs: Any, root: str) -> None:
        self.fs = fs
        self.root = root.rstrip("/")

    def _names(self, sub: str) -> list[str]:
        try:
            paths = self.fs.ls(f"{self.root}/{sub}", detail=False)
        except FileNotFoundError:
            return []
        return sorted(PurePosixPath(p).name for p in paths if p.endswith(".json"))

    def _read(self, sub: str, name: str) -> dict[str, Any]:
        return json.loads(self.fs.cat_file(f"{self.root}/{sub}/{name}"))

    def state(self) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """(path -> entry, log entries not yet covered by a snapshot)."""
        files: dict[str, dict[str, Any]] = {}
        covered: set[str] = set()
        snapshots = self._names(SNAPSHOTS)
        if snapshots:
            snap = self._read(SNAPSHOTS, snapshots[-1])
            files, covered = dict(snap["files"]), set(snap["covers"])
        pending = []
        for name in self._names(LOG):
            if name in covered:
                continue
            try:
                changes = self._read(LOG, name)["changes"]
            except FileNotFoundError:
                continue
            pending.append(name)
            for path, entry in changes.items():
                if entry is None:
                    files.pop(path, None)
                else:
                    files[path] = entry
        return files, pending

    def blob(self, sha: str) -> str:
        return f"{self.root}/{BLOBS}/{sha[:2]}/{sha}"

    def put_blob(self, path: Path, sha: str) -> None:
        target = self.blob(sha)
        if self.fs.exists(target):
            return
        self.fs.makedirs(f"{self.root}/{BLOBS}/{sha[:2]}", exist_ok=True)
        if _is_local(self.fs):  # object stores write atomically; a local copy needs a rename
            tmp = f"{target}.tmp-{uuid.uuid4().hex[:8]}"
            self.fs.put_file(str(path), tmp)
            try:
                os.replace(tmp, target)
            except PermissionError:  # Windows: another writer holds the same blob open; it has the same content
                if not os.path.exists(target):
                    raise
                os.remove(tmp)
        else:
            self.fs.put_file(str(path), target)

    def get_blob(self, sha: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.neocompute-tmp")
        self.fs.get_file(self.blob(sha), str(tmp))
        os.replace(tmp, dest)

    def append(self, changes: dict[str, dict[str, Any] | None], writer: str = "") -> str:
        name = _entry_name()
        self.fs.makedirs(f"{self.root}/{LOG}", exist_ok=True)
        self.fs.pipe_file(f"{self.root}/{LOG}/{name}", json.dumps({"changes": changes, "writer": writer}).encode())
        return name

    def compact(self, force: bool = False) -> bool:
        """Fold the log into a snapshot once it is long; delete what the snapshot made redundant."""
        files, pending = self.state()
        if not pending or (len(pending) < COMPACT_AFTER and not force):
            return False
        logs = self._names(LOG)
        self.fs.makedirs(f"{self.root}/{SNAPSHOTS}", exist_ok=True)
        self.fs.pipe_file(
            f"{self.root}/{SNAPSHOTS}/{_entry_name()}", json.dumps({"covers": logs, "files": files}).encode()
        )
        cutoff = time.time_ns() - _GRACE_NS
        for name in logs:
            if int(name.split("-")[0]) < cutoff:
                try:
                    self.fs.rm_file(f"{self.root}/{LOG}/{name}")
                except FileNotFoundError:
                    pass
        for name in self._names(SNAPSHOTS)[:-2]:
            if int(name.split("-")[0]) < cutoff:
                try:
                    self.fs.rm_file(f"{self.root}/{SNAPSHOTS}/{name}")
                except FileNotFoundError:
                    pass
        return True

    def write_tree(self, src: Path, prefix: str = "", writer: str = "") -> int:
        """Add or replace the files of ``src`` (under ``prefix``) in one commit. Returns the file count."""
        changes: dict[str, dict[str, Any] | None] = {}
        for relative, path in walk_files(src) if src.is_dir() else [(src.name, src)]:
            sha = sha256_file(path)
            self.put_blob(path, sha)
            key = f"{prefix.strip('/')}/{relative}" if prefix.strip("/") else relative
            changes[key] = {"sha": sha, "size": path.stat().st_size, "mode": _mode(path)}
        if changes:
            self.append(changes, writer)
            self.compact()
        return len(changes)

    def read_tree(self, dest: Path, prefix: str = "") -> int:
        files, _ = self.state()
        count = 0
        prefix = prefix.strip("/")
        for path, entry in files.items():
            if prefix and not (path == prefix or path.startswith(prefix + "/")):
                continue
            relative = path[len(prefix) :].lstrip("/") if prefix else path
            target = _safe_dest(dest, relative or PurePosixPath(path).name)
            self.get_blob(entry["sha"], target)
            target.chmod(entry.get("mode", 0o644))
            count += 1
        return count

    def remove(self, paths: list[str], writer: str = "") -> None:
        self.append({p: None for p in paths}, writer)


class MountedVolume:
    """A writable volume checked out in this job, with background commits."""

    def __init__(self, name: str, log: VolumeLog, dest: Path, writer: str) -> None:
        self.name = name
        self.log = log
        self.dest = dest
        self.writer = writer
        self.index: dict[str, tuple[int, int, str]] = {}  # path -> (size, mtime_ns, sha)
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _record(self, relative: str, sha: str) -> None:
        st = (self.dest / relative).stat()
        self.index[relative] = (st.st_size, st.st_mtime_ns, sha)

    def mount(self) -> int:
        files, _ = self.log.state()
        self.dest.mkdir(parents=True, exist_ok=True)
        for path, entry in files.items():
            target = _safe_dest(self.dest, path)
            self.log.get_blob(entry["sha"], target)
            target.chmod(entry.get("mode", 0o644))
            self._record(path, entry["sha"])
        return len(files)

    def _changes(self) -> tuple[dict[str, dict[str, Any] | None], dict[str, tuple[Path, str]]]:
        changes: dict[str, dict[str, Any] | None] = {}
        uploads: dict[str, tuple[Path, str]] = {}
        seen = set()
        for relative, path in walk_files(self.dest):
            seen.add(relative)
            st = path.stat()
            known = self.index.get(relative)
            if known and known[0] == st.st_size and known[1] == st.st_mtime_ns:
                continue
            sha = sha256_file(path)
            if known and known[2] == sha:
                self.index[relative] = (st.st_size, st.st_mtime_ns, sha)
                continue
            changes[relative] = {"sha": sha, "size": st.st_size, "mode": _mode(path)}
            uploads[relative] = (path, sha)
        for relative in set(self.index) - seen:
            changes[relative] = None
        return changes, uploads

    def commit(self) -> bool:
        """Upload changed files and record them. Returns ``False`` if nothing changed."""
        with self.lock:
            changes, uploads = self._changes()
            if not changes:
                return False
            for path, sha in uploads.values():
                self.log.put_blob(path, sha)
            self.log.append(changes, self.writer)
            for relative, entry in changes.items():
                if entry is None:
                    self.index.pop(relative, None)
                else:
                    self._record(relative, entry["sha"])
            try:
                self.log.compact()
            except Exception as exc:  # compaction is housekeeping
                print(f"[neocompute] could not compact volume {self.name}: {exc}", flush=True)
            return True

    def reload(self) -> None:
        """Commit local changes, then take in what other jobs committed."""
        self.commit()
        with self.lock:
            files, _ = self.log.state()
            for path, entry in files.items():
                known = self.index.get(path)
                if known is None or known[2] != entry["sha"]:
                    target = _safe_dest(self.dest, path)
                    self.log.get_blob(entry["sha"], target)
                    target.chmod(entry.get("mode", 0o644))
                    self._record(path, entry["sha"])
            for path in set(self.index) - set(files):
                (self.dest / path).unlink(missing_ok=True)
                self.index.pop(path, None)

    def start_background(self, interval: float) -> None:
        if interval <= 0:
            return

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.commit()
                except Exception as exc:
                    print(f"[neocompute] background commit of volume {self.name} failed: {exc}", flush=True)

        self._thread = threading.Thread(target=loop, name=f"neocompute-volume-{self.name}", daemon=True)
        self._thread.start()

    def stop_background(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)

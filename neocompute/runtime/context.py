"""Job context: volumes and checkpoints inside a running job.

The client adds ``context.json`` to the job's inputs. It names the logical
call (which survives failover), the volumes to sync, and where checkpoints
go. Everything here needs only the standard library and fsspec, so it runs
in any worker.

Volumes are snapshots. A volume's storage prefix holds::

    HEAD.json                  {"version": 3, "sha256": "...", "size": 1234, ...}
    snapshots/000003.tar.gz    deterministic archive of the whole directory

Before the function runs, the worker extracts the HEAD snapshot at the
volume's target. After the function returns (or when the function calls
``Volume.commit()``), a writable volume whose contents changed is archived
as version ``base + 1``. HEAD then moves only if it still names the base
version; otherwise the commit fails with a conflict and the new snapshot is
deleted. The client also makes sure at most one running job writes a given
volume, so a conflict means someone wrote the volume from somewhere else.
Object stores have no compare-and-swap, so this check is best effort.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

CONTEXT_FILE = "context.json"
ENV_CONTEXT = "NEOCOMPUTE_CONTEXT"
HEAD_FILE = "HEAD.json"
SNAPSHOTS = "snapshots"
KEEP_SNAPSHOTS = 5


class VolumeConflictError(RuntimeError):
    """The volume changed in storage since this job read it."""


def snapshot_key(version: int) -> str:
    return f"{SNAPSHOTS}/{version:06d}.tar.gz"


# Deterministic archives


def _walk(root: Path) -> list[Path]:
    paths: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        base = Path(dirpath)
        paths.extend(base / d for d in dirnames)
        paths.extend(base / f for f in sorted(filenames))
    return paths


def archive_dir(root: Path) -> bytes:
    """A gzipped tar of ``root``'s contents with fixed metadata, so equal trees give equal bytes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, compresslevel=6) as tar:
        for path in _walk(root):
            if path.is_symlink():
                continue  # links may point outside the volume
            info = tar.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
            info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
            info.mode = 0o755 if path.is_dir() or os.access(path, os.X_OK) else 0o644
            if info.isfile():
                with open(path, "rb") as f:
                    tar.addfile(info, f)
            elif info.isdir():
                tar.addfile(info)
    data = bytearray(buf.getvalue())
    data[4:8] = b"\0\0\0\0"  # gzip header mtime
    return bytes(data)


def tree_digest(root: Path) -> str:
    """Hash of names and contents, cheaper than archiving to detect changes."""
    h = hashlib.sha256()
    if not root.exists():
        return h.hexdigest()
    for path in _walk(root):
        if path.is_symlink():
            continue
        h.update(path.relative_to(root).as_posix().encode() + b"\0")
        if path.is_file():
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        h.update(b"\1")
    return h.hexdigest()


def extract_archive(data: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:
            root = dest.resolve()
            for member in tar.getmembers():
                if not (dest / member.name).resolve().is_relative_to(root) or member.issym() or member.islnk():
                    raise ValueError(f"Unsafe path in archive: {member.name!r}")
            tar.extractall(dest)


# Storage access


def _fs(url: str, options: dict[str, Any]) -> tuple[Any, str]:
    import fsspec

    return fsspec.core.url_to_fs(url, **options)


def read_head(fs: Any, root: str) -> dict[str, Any]:
    try:
        return json.loads(fs.cat_file(f"{root}/{HEAD_FILE}"))
    except FileNotFoundError:
        return {"version": 0}


def prune(fs: Any, root: str, current: int, keep: int = KEEP_SNAPSHOTS) -> None:
    """Delete snapshots older than the last ``keep`` versions."""
    try:
        names = fs.ls(f"{root}/{SNAPSHOTS}", detail=False)
    except FileNotFoundError:
        return
    for name in names:
        stem = PurePosixPath(name).name.split(".")[0]
        if stem.isdigit() and int(stem) <= current - keep:
            try:
                fs.rm_file(name)
            except FileNotFoundError:
                pass


def commit_snapshot(
    fs: Any, root: str, data: bytes, base_version: int, writer: str, keep: int = KEEP_SNAPSHOTS
) -> dict[str, Any]:
    """Store ``data`` as version ``base_version + 1`` if HEAD still names ``base_version``."""
    version = base_version + 1
    key = f"{root}/{snapshot_key(version)}"
    head = read_head(fs, root)
    if int(head["version"]) != base_version:
        raise VolumeConflictError(f"volume is at version {head['version']}, this job read version {base_version}")
    fs.makedirs(f"{root}/{SNAPSHOTS}", exist_ok=True)
    fs.pipe_file(key, data)
    head = read_head(fs, root)  # re-check: narrows the window, cannot close it
    if int(head["version"]) != base_version:
        fs.rm_file(key)
        raise VolumeConflictError(f"volume moved to version {head['version']} while committing")
    new_head = {
        "version": version,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "updated_at": time.time(),
        "writer": writer,
    }
    fs.pipe_file(f"{root}/{HEAD_FILE}", json.dumps(new_head).encode())
    prune(fs, root, version, keep)
    return new_head


def fetch_snapshot(fs: Any, root: str, head: dict[str, Any]) -> bytes | None:
    if not head.get("version"):
        return None
    data = fs.cat_file(f"{root}/{snapshot_key(int(head['version']))}")
    if head.get("sha256") and hashlib.sha256(data).hexdigest() != head["sha256"]:
        raise ValueError(f"Snapshot {head['version']} at {root} does not match its checksum")
    return data


# In-job state


class _MountedVolume:
    def __init__(self, spec: dict[str, Any], dest: Path, base_version: int, digest: str) -> None:
        self.name: str = spec["name"]
        self.url: str = spec["url"]
        self.read_only: bool = bool(spec.get("read_only"))
        self.dest = dest
        self.base_version = base_version
        self.digest = digest


class JobContext:
    """Volumes and checkpoint location of the job running in this process."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.call_id: str = spec.get("call_id", "")
        self.job_id: str = spec.get("job_id", "")
        self.attempt: int = int(spec.get("attempt", 1))
        self.options: dict[str, Any] = spec.get("storage_options", {})
        self.checkpoint_url: str | None = spec.get("checkpoint_url")
        self.volumes: dict[str, _MountedVolume] = {}
        self.checkpointed = False

    def mount_volumes(self, job_dir: Path, fallback_root: Path) -> dict[str, str]:
        """Extract each volume's HEAD snapshot. Returns target -> local path for targets placed elsewhere."""
        path_map: dict[str, str] = {}
        for spec in self.spec.get("volumes", []):
            fs, root = _fs(spec["url"], self.options)
            head = read_head(fs, root)
            data = fetch_snapshot(fs, root, head)
            target = spec["target"]
            dest = _usable_dir(Path(target), fallback_root / PurePosixPath(target).relative_to("/"))
            if dest != Path(target):
                path_map[target] = str(dest)
            if data is not None:
                extract_archive(data, dest)
            version = int(head.get("version", 0))
            self.volumes[spec["name"]] = _MountedVolume(spec, dest, version, tree_digest(dest))
            print(f"[neocompute] volume {spec['name']} v{version} at {target}", flush=True)
        return path_map

    def commit(self, name: str | None = None) -> dict[str, int]:
        """Commit changed writable volumes (or just ``name``). Returns name -> new version."""
        committed: dict[str, int] = {}
        for volume in self.volumes.values():
            if name is not None and volume.name != name:
                continue
            if volume.read_only:
                if name is not None:
                    raise PermissionError(f"Volume {volume.name!r} is mounted read-only")
                continue
            digest = tree_digest(volume.dest)
            if digest == volume.digest:
                continue
            fs, root = _fs(volume.url, self.options)
            head = commit_snapshot(fs, root, archive_dir(volume.dest), volume.base_version, self.job_id)
            volume.base_version, volume.digest = int(head["version"]), digest
            committed[volume.name] = volume.base_version
            print(f"[neocompute] committed volume {volume.name} v{volume.base_version}", flush=True)
        if name is not None and name not in self.volumes:
            raise KeyError(f"Volume {name!r} is not mounted in this job")
        return committed


def _usable_dir(target: Path, fallback: Path) -> Path:
    """``target`` if it can be created empty and written, else ``fallback``. Existing files are never removed."""
    for candidate in (target, fallback):
        try:
            if candidate.exists() and any(candidate.iterdir()):
                continue  # not ours to overwrite
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".neocompute-write-test"
            probe.write_bytes(b"")
            probe.unlink()
            return candidate
        except OSError:
            continue
    raise OSError(f"Could not create a writable directory for {target}")


_current: JobContext | None = None


def load(job_dir: Path) -> JobContext | None:
    """Read ``context.json`` from the job directory and make it the current context."""
    global _current
    path = job_dir / CONTEXT_FILE
    if not path.exists():
        _current = None
        os.environ.pop(ENV_CONTEXT, None)
        return None
    _current = JobContext(json.loads(path.read_text()))
    os.environ[ENV_CONTEXT] = str(path)
    return _current


def current() -> JobContext | None:
    """The running job's context, or ``None`` outside a job."""
    global _current
    if _current is None and os.environ.get(ENV_CONTEXT):
        path = Path(os.environ[ENV_CONTEXT])
        if path.exists():
            _current = JobContext(json.loads(path.read_text()))
    return _current


def reset() -> None:
    global _current
    _current = None

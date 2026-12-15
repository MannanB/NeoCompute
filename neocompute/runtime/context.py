"""Job context: volumes and checkpoints inside a running job.

The client adds ``context.json`` to the job's inputs. It names the logical
call (which survives failover), the volumes to mount and where checkpoints
go. Everything here needs only the standard library and fsspec, so it runs
in any worker. The volume formats are described in
``neocompute.runtime.volumes``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any

from neocompute.runtime import volumes as _volumes

CONTEXT_FILE = "context.json"
ENV_CONTEXT = "NEOCOMPUTE_CONTEXT"


def tree_digest(root: Path) -> str:
    """Hash of names and contents of the files under ``root`` (or of one file)."""
    h = hashlib.sha256()
    if not root.exists():
        return h.hexdigest()
    files = [(root.name, root)] if root.is_file() else _volumes.walk_files(root)
    for relative, path in files:
        h.update(relative.encode() + b"\0")
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        h.update(b"\1")
    return h.hexdigest()


def _fs(url: str, options: dict[str, Any]) -> tuple[Any, str]:
    return _volumes.fs_for(url, options)


class JobContext:
    """Volumes and checkpoint location of the job running in this process."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.call_id: str = spec.get("call_id", "")
        self.job_id: str = spec.get("job_id", "")
        self.attempt: int = int(spec.get("attempt", 1))
        checkpoint = spec.get("checkpoint") or {}
        self.checkpoint_url: str | None = checkpoint.get("url")
        self.checkpoint_options: dict[str, Any] = checkpoint.get("options", {})
        self.volumes: dict[str, _volumes.MountedVolume] = {}
        self.checkpointed = False
        home = spec.get("home") or {}
        self.home_url: str | None = home.get("url")
        self.home_options: dict[str, Any] = home.get("options", {})
        self.function: str = spec.get("function", "")

    def home(self) -> tuple[Any, str]:
        """The home's filesystem and root path, from inside the job."""
        if not self.home_url:
            raise RuntimeError("This job was not given a home")
        return _volumes.fs_for(self.home_url, self.home_options)

    def mount_volumes(self, job_dir: Path, fallback_root: Path) -> dict[str, str]:
        """Mount every volume. Returns target -> local path for targets placed elsewhere."""
        path_map: dict[str, str] = {}
        interval = float(os.environ.get(_volumes.ENV_COMMIT_INTERVAL, _volumes.DEFAULT_COMMIT_INTERVAL))
        for spec in self.spec.get("volumes", []):
            target = spec["target"]
            dest = _usable_dir(Path(target), fallback_root / PurePosixPath(target).relative_to("/"))
            if spec["kind"] == "source":
                actual = _volumes.mount_source(spec, dest, job_dir)
                where = "kept" if actual != dest else "ready"
            else:
                fs, root = _volumes.fs_for(spec["url"], spec.get("options"))
                volume = _volumes.MountedVolume(spec["name"], _volumes.VolumeLog(fs, root), dest, self.job_id)
                count = volume.mount()
                volume.start_background(interval)
                self.volumes[spec["name"]] = volume
                actual, where = dest, f"{count} files"
            if actual != dest and dest == Path(target):
                try:  # point the requested path at the provider's copy
                    dest.rmdir()
                    os.symlink(actual, target)
                    actual = Path(target)
                except OSError:
                    pass
            if actual != Path(target):
                path_map[target] = str(actual)
            print(f"[neocompute] volume {spec['name']} at {target} ({where})", flush=True)
        return path_map

    def _selected(self, name: str | None) -> list[_volumes.MountedVolume]:
        if name is None:
            return list(self.volumes.values())
        if name not in self.volumes:
            raise KeyError(f"Volume {name!r} is not mounted writable in this job")
        return [self.volumes[name]]

    def commit(self, name: str | None = None) -> list[str]:
        """Commit changed writable volumes (or just ``name``). Returns the names that changed."""
        return [v.name for v in self._selected(name) if v.commit()]

    def reload(self, name: str | None = None) -> None:
        for volume in self._selected(name):
            volume.reload()

    def finish(self) -> list[str]:
        """Stop background commits and commit what is left."""
        for volume in self.volumes.values():
            volume.stop_background()
        return self.commit()


def _usable_dir(target: Path, fallback: Path) -> Path:
    """``target`` if it can be created empty and written, else ``fallback``. Existing files are never removed.

    On Windows a mount path like ``/data`` would land at the drive root (``C:\\data``), so the fallback is always used.
    """
    for candidate in (fallback,) if os.name == "nt" else (target, fallback):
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
    _current = JobContext(json.loads(path.read_text(encoding="utf-8")))
    os.environ[ENV_CONTEXT] = str(path)
    return _current


def current() -> JobContext | None:
    """The running job's context, or ``None`` outside a job."""
    global _current
    if _current is None and os.environ.get(ENV_CONTEXT):
        path = Path(os.environ[ENV_CONTEXT])
        if path.exists():
            _current = JobContext(json.loads(path.read_text(encoding="utf-8")))
    return _current


def reset() -> None:
    global _current
    _current = None


def is_local() -> bool:
    """``False`` inside a neocompute job, ``True`` everywhere else."""
    return current() is None


def current_function_call_id() -> str | None:
    """The call id of the job running this code (it stays the same across retries and failover)."""
    ctx = current()
    return ctx.call_id if ctx is not None else None


def current_input_id() -> str | None:
    """The job id of the attempt running this code."""
    ctx = current()
    return ctx.job_id if ctx is not None else None

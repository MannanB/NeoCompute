"""Volumes: directories that outlive jobs.

A volume with a ``source`` is read-only and built where the job runs::

    data  = nc.Volume("chat", source="hf://datasets/org/chat@9f2c1e")
    model = nc.Volume("llama", source="hf://meta-llama/Llama-3.1-8B")
    toks  = nc.Volume("chat-tok", source=tokenize)          # tokenize(dest) runs in the job
    mine  = nc.Volume("labels", source="./labels")          # data on this machine

Each provider with storage of its own keeps the build, so later jobs there
reuse it; on another provider it is built again rather than copied. A
changed source (new commit, edited files, edited function) is a new build.

A volume without a source is writable::

    runs = nc.Volume("runs")

It lives in your home storage (``Config.home``), shared by every provider,
or without one, separately on each provider that has storage. Writes are
saved in the background, when the function ends and on ``commit()``; jobs
writing the same volume at once all keep their changes, and for the same
file the later write wins. ``reload()`` takes in other jobs' changes.

From this machine: ``ls()``, ``download()``, ``upload()``, ``delete()``.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from neocompute.config import get_config
from neocompute.core import volumes as cv
from neocompute.core.workload import VolumeMount
from neocompute.runtime import context
from neocompute.runtime import volumes as rv

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class VolumeInfo(BaseModel):
    name: str
    files: int
    bytes: int
    updated_at: datetime | None
    url: str


class Volume:
    def __init__(self, name: str, source: str | os.PathLike[str] | Callable[..., Any] | None = None) -> None:
        if not _NAME.match(name):
            raise ValueError(f"Invalid volume name {name!r}: use letters, digits, '.', '_' or '-'")
        self.name = name
        self.source = source
        self._spec = cv.parse_source(source) if source is not None else None

    @property
    def writable(self) -> bool:
        return self.source is None

    def __repr__(self) -> str:
        return f"Volume({self.name!r}{f', source={self.source!r}' if self.source is not None else ''})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Volume) and (other.name, other._spec) == (self.name, self._spec)

    def __hash__(self) -> int:
        return hash(("Volume", self.name))

    def _mount(self, target: str) -> VolumeMount:
        """Resolve the source now (pins, content hashes) for one call."""
        if self._spec is None:
            return VolumeMount(name=self.name, target=target)
        fn = self.source if self._spec["kind"] == "fn" else None
        source, key, payload = cv.resolve(self._spec, fn, get_config())  # type: ignore[arg-type]
        source["describe"] = cv.describe(source, fn)  # type: ignore[arg-type]
        return VolumeMount(name=self.name, target=target, source=source, key=key, payload=payload)

    # Inside a job

    def _job_context(self) -> context.JobContext:
        ctx = context.current()
        if ctx is None:
            raise RuntimeError(f"Volume.{'commit' if self.writable else 'reload'}() works inside a neocompute job")
        return ctx

    def commit(self) -> bool:
        """Inside a job: save changes now. Returns ``False`` if nothing changed."""
        return bool(self._job_context().commit(self.name))

    def reload(self) -> None:
        """Inside a job: save local changes, then take in what other jobs saved."""
        self._job_context().reload(self.name)

    # From this machine

    def _log(self) -> tuple[rv.VolumeLog, str]:
        if not self.writable:
            raise TypeError(f"Volume {self.name!r} is built from its source; use download() to build it here")
        return cv.volume_log(self.name, get_config())

    def info(self) -> VolumeInfo:
        log, url = self._log()
        files, pending = log.state()
        stamps = [int(n.split("-")[0]) for n in pending]
        return VolumeInfo(
            name=self.name,
            files=len(files),
            bytes=sum(int(e["size"]) for e in files.values()),
            updated_at=datetime.fromtimestamp(max(stamps) / 1e9, timezone.utc) if stamps else None,
            url=url,
        )

    def ls(self, path: str = "") -> list[str]:
        """Files in the volume (under ``path``)."""
        if not self.writable:
            with tempfile.TemporaryDirectory(prefix="neocompute-volume-") as tmp:
                self.download(tmp)
                return sorted(rel for rel, _ in rv.walk_files(Path(tmp) / path.strip("/")))
        files, _ = self._log()[0].state()
        prefix = path.strip("/")
        return sorted(p for p in files if not prefix or p == prefix or p.startswith(prefix + "/"))

    def download(self, dest: str | Path, path: str = "") -> int:
        """Copy the volume (or ``path`` in it) into ``dest``. A source volume is built here. Returns the file count."""
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if self.writable:
            return self._log()[0].read_tree(dest, path)
        mount = self._mount("/volume")
        source = dict(mount.source or {})
        if source["kind"] == "local":
            src = Path(source["path"]) / path.strip("/")
            if src.is_file():
                shutil.copy2(src, dest / src.name)
            else:
                shutil.copytree(src, dest, dirs_exist_ok=True)
        else:
            with tempfile.TemporaryDirectory(prefix="neocompute-volume-") as tmp:
                job_dir = Path(tmp)
                if mount.payload is not None:
                    (job_dir / "fn.pkl").write_bytes(mount.payload)
                    source["payload"] = "fn.pkl"
                rv.build_source(source, job_dir / "build", job_dir)
                src = job_dir / "build" / path.strip("/")
                if src.is_file():
                    shutil.copy2(src, dest / src.name)
                else:
                    shutil.copytree(src, dest, dirs_exist_ok=True)
        return len(rv.walk_files(dest))

    def upload(self, src: str | Path, path: str = "") -> int:
        """Add the files of ``src`` (a file or directory) at ``path``, replacing files with the same names."""
        src = Path(src)
        if not src.exists():
            raise FileNotFoundError(src)
        return self._log()[0].write_tree(src, path, writer="client")

    def remove(self, *paths: str) -> None:
        """Delete files from the volume."""
        self._log()[0].remove([p.strip("/") for p in paths], writer="client")

    def delete(self) -> None:
        """Delete the whole volume and its history."""
        log, _ = self._log()
        try:
            log.fs.rm(log.root, recursive=True)
        except FileNotFoundError:
            pass


def list_volumes() -> list[VolumeInfo]:
    """Writable volumes in the home storage (or, without one, on this machine)."""
    config = get_config()
    log, url = cv.volume_log("_", config)
    base = log.root.rsplit("/", 1)[0]
    try:
        names = sorted(p.rstrip("/").rsplit("/", 1)[-1] for p in log.fs.ls(base, detail=False))
    except FileNotFoundError:
        return []
    infos = []
    for name in names:
        if _NAME.match(name):
            try:
                infos.append(Volume(name).info())
            except Exception:
                continue
    return infos

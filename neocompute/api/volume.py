"""Named persistent volumes, synced as snapshots across providers.

A volume is a directory that outlives jobs. It is stored as snapshots in
``Config.storage`` (or, without it, in the state dir, which only the local
provider can reach). A job downloads the latest snapshot before the
function runs and, if it may write, uploads a new snapshot when the
function returns and the contents changed. Inside the job,
``Volume.commit()`` uploads earlier, for example after each epoch.

Only one running job may write a volume at a time: other jobs that write
it wait to start. Mount it read-only to run many readers in parallel::

    data = nc.Volume("datasets")

    @app.function(volumes={"/data": data.read_only()})
    def evaluate(split): ...

There is no shared filesystem and no merging: each snapshot is the whole
volume, so volumes suit datasets, model weights and results up to a few
gigabytes rather than large, constantly changing trees.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from neocompute._sync import run_sync
from neocompute.config import get_config
from neocompute.runtime import context

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class VolumeInfo(BaseModel):
    name: str
    version: int
    size: int
    updated_at: datetime | None
    writer: str | None
    url: str


class Volume:
    def __init__(self, name: str, *, read_only: bool = False) -> None:
        if not _NAME.match(name):
            raise ValueError(f"Invalid volume name {name!r}: use letters, digits, '.', '_' or '-'")
        self.name = name
        self.is_read_only = read_only

    def __repr__(self) -> str:
        return f"Volume({self.name!r}{', read_only=True' if self.is_read_only else ''})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Volume) and other.name == self.name and other.is_read_only == self.is_read_only

    def __hash__(self) -> int:
        return hash(("Volume", self.name, self.is_read_only))

    def read_only(self) -> Volume:
        """The same volume, mounted without write-back. Read-only mounts never wait for a writer."""
        return Volume(self.name, read_only=True)

    # Inside a job

    def commit(self) -> int | None:
        """Inside a job: upload the volume now if it changed. Returns the new version, or ``None`` if unchanged."""
        ctx = context.current()
        if ctx is None:
            raise RuntimeError("Volume.commit() works inside a neocompute job; use Volume.upload() from a client")
        return ctx.commit(self.name).get(self.name)

    # From a client

    def _location(self) -> tuple[Any, str, str]:
        from neocompute.core.jobcontext import shared_storage, volume_url

        storage = shared_storage(get_config())
        storage._prepare()
        url = volume_url(storage, self.name)
        fs, root = context._fs(url, storage.options)
        return fs, root, url

    async def info_async(self) -> VolumeInfo:
        def _info() -> VolumeInfo:
            fs, root, url = self._location()
            head = context.read_head(fs, root)
            updated = head.get("updated_at")
            return VolumeInfo(
                name=self.name,
                version=int(head.get("version", 0)),
                size=int(head.get("size", 0)),
                updated_at=datetime.fromtimestamp(updated, timezone.utc) if updated else None,
                writer=head.get("writer"),
                url=url,
            )

        return await asyncio.to_thread(_info)

    def info(self) -> VolumeInfo:
        """Latest version, its archive size and who wrote it. Version 0 means empty."""
        return run_sync(self.info_async())

    def version(self) -> int:
        return self.info().version

    def history(self) -> list[int]:
        """Versions whose snapshots are still kept (the last few)."""
        fs, root, _ = self._location()
        try:
            names = fs.ls(f"{root}/{context.SNAPSHOTS}", detail=False)
        except FileNotFoundError:
            return []
        stems = (Path(n).name.split(".")[0] for n in names)
        return sorted(int(s) for s in stems if s.isdigit())

    def _check_no_writer(self) -> None:
        from neocompute.core.scheduler import get_scheduler

        writers = get_scheduler().store.volume_writers(self.name)
        if writers:
            raise RuntimeError(f"Volume {self.name!r} is being written by job {writers[0].job_id}; try again later")

    def upload(self, source: str | Path) -> int:
        """Replace the volume's contents with the directory ``source``. Returns the new version."""
        source = Path(source)
        if not source.is_dir():
            raise NotADirectoryError(source)
        self._check_no_writer()
        fs, root, _ = self._location()
        base = int(context.read_head(fs, root).get("version", 0))
        head = context.commit_snapshot(fs, root, context.archive_dir(source), base, writer="client")
        return int(head["version"])

    def download(self, dest: str | Path, version: int | None = None) -> int:
        """Extract the volume (latest version, or ``version``) into ``dest``. Returns the version written."""
        fs, root, _ = self._location()
        head = context.read_head(fs, root)
        if version is not None and version != head.get("version"):
            head = {"version": version}
        data = context.fetch_snapshot(fs, root, head)
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if data is not None:
            context.extract_archive(data, dest)
        return int(head.get("version", 0))

    def files(self) -> list[str]:
        """Paths in the latest snapshot."""
        with tempfile.TemporaryDirectory(prefix="neocompute-volume-") as tmp:
            self.download(tmp)
            root = Path(tmp)
            return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())

    def delete(self) -> None:
        """Delete every snapshot of the volume."""
        self._check_no_writer()
        fs, root, _ = self._location()
        try:
            fs.rm(root, recursive=True)
        except FileNotFoundError:
            pass


def list_volumes() -> list[VolumeInfo]:
    """Volumes that have at least one snapshot in the configured storage."""
    from neocompute.core.jobcontext import shared_storage

    storage = shared_storage(get_config())
    names = sorted({k.split("/")[1] for k in run_sync(storage.list("volumes")) if k.count("/") >= 2})
    infos = []
    for name in names:
        try:
            infos.append(Volume(name).info())
        except (ValueError, json.JSONDecodeError):
            continue
    return infos

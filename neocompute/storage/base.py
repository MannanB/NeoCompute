"""Storage: a prefix in an fsspec filesystem, addressed by relative keys."""

from __future__ import annotations

import asyncio
from typing import Any

import fsspec


class Storage:
    """Files under ``url``, for example ``file:///tmp/x``, ``s3://bucket/prefix`` or ``memory://x``.

    Subclasses add what a remote worker needs to reach the same files:
    pip requirements, non-secret options and credentials (sent as secrets).
    """

    remote_accessible: bool = True
    owner: str | None = None
    """The provider this storage belongs to (its jobs reach it fastest), if any."""

    def __init__(self, url: str, **options: Any) -> None:
        self.url = url.rstrip("/")
        self.options = options
        self._fs: fsspec.AbstractFileSystem | None = None
        self._root = ""

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.url!r})"

    @property
    def fs(self) -> fsspec.AbstractFileSystem:
        if self._fs is None:
            self._fs, self._root = fsspec.core.url_to_fs(self.url, **self.options)
        return self._fs

    def _path(self, key: str) -> str:
        self.fs  # noqa: B018 - resolves _root
        key = key.strip("/")
        return f"{self._root.rstrip('/')}/{key}" if key else self._root

    def url_for(self, key: str) -> str:
        return f"{self.url}/{key.strip('/')}"

    # Remote access

    def remote_requirements(self) -> list[str]:
        """pip requirements a worker needs to read and write this storage."""
        return ["fsspec"]

    def remote_options(self) -> dict[str, Any]:
        """fsspec options for the worker. Must not contain secrets."""
        return {}

    def remote_secrets(self) -> dict[str, str]:
        """Credentials for the worker, passed through the provider's secret mechanism."""
        return {}

    def remote_secrets_for(self, provider: str) -> dict[str, str]:
        """``remote_secrets`` for jobs on ``provider`` (its own jobs may need none)."""
        return self.remote_secrets()

    def reachable_from(self, provider: str) -> str | None:
        """``None`` if jobs on ``provider`` can use this storage, else why not."""
        return None if self.remote_accessible else f"storage {self.url} is on this machine"

    # Operations (blocking fsspec calls run in a thread)

    def _prepare(self) -> None:
        """Hook to create buckets etc. before the first write."""

    async def put(self, key: str, data: bytes) -> None:
        def _put() -> None:
            self._prepare()
            self.fs.pipe_file(self._path(key), data)

        await asyncio.to_thread(_put)

    async def get(self, key: str) -> bytes:
        """Read ``key``; raises ``FileNotFoundError`` if missing."""
        return await asyncio.to_thread(self.fs.cat_file, self._path(key))

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self.fs.exists, self._path(key))

    async def list(self, prefix: str = "") -> list[str]:
        base = self._path(prefix)

        def _list() -> list[str]:
            try:
                found = self.fs.find(base)
            except FileNotFoundError:
                return []
            root = self._root.rstrip("/") + "/"
            return sorted(p[len(root) :] if p.startswith(root) else p for p in found)

        return await asyncio.to_thread(_list)

    async def delete_prefix(self, prefix: str) -> None:
        def _rm() -> None:
            try:
                self.fs.rm(self._path(prefix), recursive=True)
            except FileNotFoundError:
                pass

        await asyncio.to_thread(_rm)

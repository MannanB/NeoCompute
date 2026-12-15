"""``nc.Dict`` and ``nc.Queue``: small shared state kept in the home.

They work the same from your machine and from inside jobs on any provider, as
the home is what every job can reach. Standard library and fsspec only.

Each entry is one object in the home, so they suit coordination and small
values (progress, a work list, results to collect), not high rates: every
operation is a round trip to your bucket, tens of milliseconds on S3.

``Dict``: last write wins. ``Queue``: items come out in the order they were
put (per partition, by the putter's clock). Taking an item is a rename, which is
atomic on a local or mounted filesystem; on object stores (S3, GCS, HF) a
rename is a copy and a delete, so two consumers taking at the same moment can
both get the same item. Make consumers idempotent, or use one consumer per
partition.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import pickle
import secrets
import time
from collections.abc import Iterable, Iterator
from typing import Any

from neocompute._aio import blocking
from neocompute.runtime import context, serialization

_POLL = 0.2


class NotFoundError(KeyError):
    """No such Dict or Queue (and ``create_if_missing`` was off)."""


def _home() -> tuple[Any, str]:
    ctx = context.current()
    if ctx is not None and ctx.home_url:
        fs, root = ctx.home()
        return fs, root.rstrip("/")
    from neocompute.config import get_config
    from neocompute.engine.jobcontext import home_storage

    storage = home_storage(get_config())
    storage._prepare()
    return storage.fs, storage._path("").rstrip("/")


def _check_name(name: str) -> str:
    if not name or not all(c.isalnum() or c in "._-" for c in name) or name.startswith("."):
        raise ValueError(f"Invalid name {name!r}: use letters, digits, '.', '_' or '-'")
    return name


class _Shared:
    _kind = ""

    def __init__(self, name: str) -> None:
        self.name = _check_name(name)
        self._fs_root: tuple[Any, str] | None = None

    def __getstate__(self) -> dict[str, Any]:
        return {"name": self.name}  # the filesystem is found again where it is unpickled

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.name = state["name"]
        self._fs_root = None

    def __repr__(self) -> str:
        return f"{type(self).__name__}.from_name({self.name!r})"

    @property
    def _fs(self) -> Any:
        if self._fs_root is None:
            self._fs_root = _home()
        return self._fs_root[0]

    @property
    def _dir(self) -> str:
        if self._fs_root is None:
            self._fs_root = _home()
        return f"{self._fs_root[1]}/{self._kind}/{self.name}"

    def _ls(self, path: str) -> list[str]:
        try:
            return sorted(p.rstrip("/").rsplit("/", 1)[-1] for p in self._fs.ls(path, detail=False))
        except FileNotFoundError:
            return []

    @classmethod
    def from_name(cls, name: str, *, create_if_missing: bool = True, environment_name: str | None = None) -> Any:
        obj = cls(name)
        meta = f"{obj._dir}/.meta"
        if not obj._fs.exists(meta):
            if not create_if_missing:
                raise NotFoundError(f"No {cls.__name__} named {name!r} in the home")
            obj._fs.pipe_file(meta, b"{}")
        return obj

    @classmethod
    @contextlib.contextmanager
    def ephemeral(cls) -> Iterator[Any]:
        """One that is deleted when the ``with`` block ends."""
        obj = cls.from_name(f"ephemeral-{secrets.token_hex(6)}")
        try:
            yield obj
        finally:
            cls.delete(obj.name)

    @classmethod
    def delete(cls, name: str, *, allow_missing: bool = True) -> None:
        obj = cls(name)
        try:
            obj._fs.rm(obj._dir, recursive=True)
        except FileNotFoundError:
            if not allow_missing:
                raise NotFoundError(name) from None

    @classmethod
    def objects(cls) -> list[str]:
        """Names of every one in the home."""
        fs, root = _home()
        try:
            return sorted(p.rstrip("/").rsplit("/", 1)[-1] for p in fs.ls(f"{root}/{cls._kind}", detail=False))
        except FileNotFoundError:
            return []


def _key_id(key: Any) -> str:
    try:
        raw = pickle.dumps(key, protocol=4)
    except Exception as exc:
        raise TypeError(f"Dict keys must be picklable: {exc}") from exc
    return hashlib.sha256(raw).hexdigest()[:40]


class Dict(_Shared):
    """A dictionary in the home: ``d = nc.Dict.from_name("progress"); d["step"] = 10``."""

    _kind = "dicts"

    def _path(self, key: Any) -> str:
        return f"{self._dir}/{_key_id(key)}.pkl"

    def _read(self, path: str) -> tuple[Any, Any]:
        return serialization.loads(self._fs.cat_file(path))

    @blocking
    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return self._read(self._path(key))[1]
        except FileNotFoundError:
            return default

    @blocking
    def put(self, key: Any, value: Any, *, skip_if_exists: bool = False) -> bool:
        path = self._path(key)
        if skip_if_exists and self._fs.exists(path):
            return False
        self._fs.pipe_file(path, serialization.dumps((key, value)))
        return True

    @blocking
    def contains(self, key: Any) -> bool:
        return bool(self._fs.exists(self._path(key)))

    @blocking
    def pop(self, key: Any, *default: Any) -> Any:
        path = self._path(key)
        try:
            value = self._read(path)[1]
        except FileNotFoundError:
            if default:
                return default[0]
            raise KeyError(key) from None
        with contextlib.suppress(FileNotFoundError):
            self._fs.rm(path)
        return value

    @blocking
    def update(self, other: Any = (), /, **kwargs: Any) -> None:
        items = list(other.items() if hasattr(other, "items") else other) + list(kwargs.items())
        for key, value in items:
            self._fs.pipe_file(self._path(key), serialization.dumps((key, value)))

    def _entries(self) -> list[str]:
        return [n for n in self._ls(self._dir) if n.endswith(".pkl")]

    @blocking
    def items(self) -> list[tuple[Any, Any]]:
        found = []
        for name in self._entries():
            try:
                found.append(self._read(f"{self._dir}/{name}"))
            except FileNotFoundError:
                continue
        return found

    @blocking
    def keys(self) -> list[Any]:
        return [k for k, _ in self.items()]

    @blocking
    def values(self) -> list[Any]:
        return [v for _, v in self.items()]

    @blocking
    def len(self) -> int:  # noqa: A003 - Modal's name
        return len(self._entries())

    @blocking
    def clear(self) -> None:
        for name in self._entries():
            with contextlib.suppress(FileNotFoundError):
                self._fs.rm(f"{self._dir}/{name}")

    def __getitem__(self, key: Any) -> Any:
        try:
            return self._read(self._path(key))[1]
        except FileNotFoundError:
            raise KeyError(key) from None

    def __setitem__(self, key: Any, value: Any) -> None:
        self.put(key, value)

    def __delitem__(self, key: Any) -> None:
        self.pop(key)

    def __contains__(self, key: Any) -> bool:
        return self.contains(key)

    def __len__(self) -> int:
        return self.len()

    def __iter__(self) -> Iterator[Any]:
        return iter(self.keys())


class Empty(Exception):
    """``Queue.get`` found nothing in time (``queue.Empty`` in spirit)."""


class Queue(_Shared):
    """A FIFO queue in the home: ``q = nc.Queue.from_name("work"); q.put(1); q.get()``."""

    _kind = "queues"
    DEFAULT = "_default"

    def _part(self, partition: str | None) -> str:
        return f"{self._dir}/{_check_name(partition) if partition else self.DEFAULT}"

    @blocking
    def put(self, value: Any, *, partition: str | None = None, block: bool = True, timeout: float | None = None) -> None:
        self.put_many([value], partition=partition)

    @blocking
    def put_many(self, values: Iterable[Any], *, partition: str | None = None, block: bool = True, timeout: float | None = None) -> None:
        base = self._part(partition)
        for value in values:
            name = f"{time.time_ns():020d}-{secrets.token_hex(4)}.pkl"
            self._fs.pipe_file(f"{base}/{name}", serialization.dumps(value))

    def _take(self, base: str, limit: int) -> list[Any]:
        taken: list[Any] = []
        claimed = f"{self._dir}/.claimed"
        for name in self._ls(base):
            if len(taken) >= limit:
                break
            if not name.endswith(".pkl"):
                continue
            mine = f"{claimed}/{name}.{os.getpid()}-{secrets.token_hex(3)}"
            try:
                self._fs.mv(f"{base}/{name}", mine)
            except (FileNotFoundError, OSError):
                continue  # someone else took it
            try:
                taken.append(serialization.loads(self._fs.cat_file(mine)))
            except FileNotFoundError:
                continue
            with contextlib.suppress(FileNotFoundError):
                self._fs.rm(mine)
        return taken

    @blocking
    def get_many(self, n_values: int, *, block: bool = True, timeout: float | None = None, partition: str | None = None) -> list[Any]:
        """Up to ``n_values`` items; waits for at least one if ``block`` (until ``timeout``, then ``[]``)."""
        base = self._part(partition)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            items = self._take(base, n_values)
            if items or not block or (deadline is not None and time.monotonic() >= deadline):
                return items
            time.sleep(_POLL)

    @blocking
    def get(self, *, block: bool = True, timeout: float | None = None, partition: str | None = None) -> Any:
        """The next item. Not blocking, or after ``timeout``: ``None`` if there is none (as Modal does)."""
        items = self.get_many(1, block=block, timeout=timeout, partition=partition)
        return items[0] if items else None

    @blocking
    def len(self, *, partition: str | None = None, total: bool = False) -> int:  # noqa: A003
        if total:
            return sum(len([n for n in self._ls(f"{self._dir}/{p}") if n.endswith(".pkl")]) for p in self._ls(self._dir) if not p.startswith("."))
        return len([n for n in self._ls(self._part(partition)) if n.endswith(".pkl")])

    @blocking
    def clear(self, *, partition: str | None = None, all: bool = False) -> None:  # noqa: A002
        targets = [f"{self._dir}/{p}" for p in self._ls(self._dir) if not p.startswith(".")] if all else [self._part(partition)]
        for target in targets:
            with contextlib.suppress(FileNotFoundError):
                self._fs.rm(target, recursive=True)

    def iterate(self, *, partition: str | None = None, item_poll_timeout: float = 0.0) -> Iterator[Any]:
        """Take items until none comes for ``item_poll_timeout`` seconds."""
        while True:
            items = self.get_many(1, block=item_poll_timeout > 0, timeout=item_poll_timeout, partition=partition)
            if not items:
                return
            yield items[0]

    def __len__(self) -> int:
        return self.len()

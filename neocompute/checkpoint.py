"""Checkpoints: save progress inside a job so a retry can resume.

A checkpoint belongs to the logical call, not to one attempt. If the job
fails for an infrastructure reason and neocompute resubmits it, possibly
on another provider, the new attempt sees the checkpoints the old one
saved::

    import neocompute as nc

    @app.function(gpu=1)
    def train(steps):
        state = nc.checkpoint.load(default={"step": 0})
        for step in range(state["step"], steps):
            ...
            if step % 100 == 0:
                nc.checkpoint.save({"step": step, "weights": weights})

Process state is never migrated: the new attempt starts the function from
the beginning, and resuming is up to the function. Checkpoints are pickled
with cloudpickle and live under ``checkpoints/<call_id>/`` in your home
storage, so any provider can resume them; without a home they stay in the
provider's own storage, and only a retry on the same provider resumes. With
neither, ``save`` warns once and does nothing, and ``load`` returns
``default``. Outside a job, the same applies.
"""

from __future__ import annotations

import re
import warnings
from pathlib import Path
from typing import Any

from neocompute.runtime import context, serialization

__all__ = ["save", "load", "exists", "names", "save_dir", "load_dir", "attempt", "call_id"]

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_warned = False


def _location() -> tuple[Any, str] | None:
    global _warned
    ctx = context.current()
    if ctx is None or not ctx.checkpoint_url:
        if not _warned:
            _warned = True
            where = "outside a neocompute job" if ctx is None else "storage this provider can reach is not configured"
            warnings.warn(f"neocompute checkpoints are disabled: {where}", RuntimeWarning, stacklevel=3)
        return None
    return context._fs(ctx.checkpoint_url, ctx.checkpoint_options)


def _mark() -> None:
    ctx = context.current()
    if ctx is not None:
        ctx.checkpointed = True


def _check(name: str) -> str:
    if not _NAME.match(name):
        raise ValueError(f"Invalid checkpoint name {name!r}: use letters, digits, '.', '_' or '-'")
    return name


def save(obj: Any, name: str = "latest") -> bool:
    """Pickle ``obj`` as checkpoint ``name``. Returns ``False`` if checkpoints are unavailable."""
    loc = _location()
    if loc is None:
        return False
    fs, root = loc
    path = f"{root}/{_check(name)}.pkl"
    fs.makedirs(root, exist_ok=True)
    fs.pipe_file(path + ".tmp", serialization.dumps(obj))
    fs.mv(path + ".tmp", path)  # a reader never sees half a file where rename is atomic
    _mark()
    return True


def load(name: str = "latest", default: Any = None) -> Any:
    """The object saved as ``name``, or ``default`` if there is none."""
    loc = _location()
    if loc is None:
        return default
    fs, root = loc
    try:
        data = fs.cat_file(f"{root}/{_check(name)}.pkl")
    except FileNotFoundError:
        return default
    return serialization.loads(data)


def exists(name: str = "latest") -> bool:
    loc = _location()
    if loc is None:
        return False
    fs, root = loc
    return bool(fs.exists(f"{root}/{_check(name)}.pkl"))


def names() -> list[str]:
    """Names of the saved checkpoints."""
    loc = _location()
    if loc is None:
        return []
    fs, root = loc
    try:
        found = fs.ls(root, detail=False)
    except FileNotFoundError:
        return []
    return sorted(Path(p).name[: -len(".pkl")] for p in found if p.endswith(".pkl"))


def save_dir(path: str | Path, name: str = "dir") -> bool:
    """Save a directory (for example a framework's checkpoint folder) as one archive."""
    loc = _location()
    if loc is None:
        return False
    fs, root = loc
    fs.makedirs(root, exist_ok=True)
    target = f"{root}/{_check(name)}.tar.gz"
    fs.pipe_file(target + ".tmp", context.archive_dir(Path(path)))
    fs.mv(target + ".tmp", target)
    _mark()
    return True


def load_dir(path: str | Path, name: str = "dir") -> bool:
    """Extract the directory saved as ``name`` into ``path``. Returns ``False`` if there is none."""
    loc = _location()
    if loc is None:
        return False
    fs, root = loc
    try:
        data = fs.cat_file(f"{root}/{_check(name)}.tar.gz")
    except FileNotFoundError:
        return False
    context.extract_archive(data, Path(path))
    return True


def attempt() -> int:
    """1 for the first attempt of this call, 2 after the first failover, and so on. 1 outside a job."""
    ctx = context.current()
    return ctx.attempt if ctx else 1


def call_id() -> str | None:
    """The logical call this job belongs to, or ``None`` outside a job."""
    ctx = context.current()
    return ctx.call_id if ctx else None

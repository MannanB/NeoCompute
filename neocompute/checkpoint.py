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

On spot machines, ``autosave`` does the same and also reacts to the machine
being reclaimed: it saves every ``every`` seconds, and at once (then stops
the attempt) when the notice arrives::

    for step in range(state["step"], steps):
        ...
        nc.checkpoint.autosave(lambda: {"step": step + 1, "weights": weights})

Process state is never migrated: the new attempt starts the function from
the beginning, and resuming is up to the function. Checkpoints are pickled
with cloudpickle and live under ``checkpoints/<call_id>/`` in your home
storage, so any provider can resume them. Outside a job, ``save`` warns once
and does nothing, and ``load`` returns ``default``.
"""

from __future__ import annotations

import inspect
import re
import time
import warnings
from pathlib import Path
from typing import Any

from neocompute.runtime import context, interrupt, serialization
from neocompute.runtime import volumes as _volumes
from neocompute.runtime.interrupt import Interrupted

__all__ = ["save", "autosave", "interrupted", "Interrupted", "load", "exists", "names", "save_dir", "load_dir", "attempt", "call_id"]

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_warned = False
_saved_at: dict[str, float] = {}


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
    with interrupt.shield():
        fs.makedirs(root, exist_ok=True)
        fs.pipe_file(path + ".tmp", serialization.dumps(obj))
        fs.mv(path + ".tmp", path)  # a reader never sees half a file where rename is atomic
        _mark()
    return True


def autosave(state: Any, name: str = "latest", every: float = 60.0) -> bool:
    """Call this once per step: saves ``state`` when the last save is ``every`` seconds old, and returns
    whether it did.

    If the machine is being taken away, saves at once and raises ``Interrupted`` to end the attempt; the
    next attempt resumes from that save. ``state`` may be a function returning the state, so that it is
    only built when it is saved.
    """
    interrupt.cooperate()
    now = time.monotonic()
    stopping = interrupt.requested()
    if not stopping and now - _saved_at.setdefault(name, now) < every:
        return False
    saved = save(state() if inspect.isroutine(state) else state, name)
    _saved_at[name] = time.monotonic()
    if stopping:
        raise Interrupted("saved a checkpoint: the machine running this attempt is being taken away")
    return saved


def interrupted() -> bool:
    """``True`` once the machine is being taken away, for loops that save in their own way::

        if nc.checkpoint.interrupted():
            trainer.save_checkpoint("/runs/last")
            raise nc.checkpoint.Interrupted

    Calling this tells neocompute to let the function stop by itself (it gets about 15 seconds)
    instead of interrupting it on the spot. Always ``False`` outside a job.
    """
    interrupt.cooperate()
    return interrupt.requested()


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
    _mark()  # used by this call: deleted with it, even if this attempt saves nothing new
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
    target = f"{root}/{_check(name)}.tar.gz"
    with interrupt.shield():
        fs.makedirs(root, exist_ok=True)
        fs.pipe_file(target + ".tmp", _volumes.pack_tree(Path(path)))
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
    _mark()
    _volumes.unpack_tree(data, Path(path))
    return True


def attempt() -> int:
    """1 for the first attempt of this call, 2 after the first failover or preemption, and so on. 1 outside a job."""
    ctx = context.current()
    return ctx.attempt if ctx else 1


def call_id() -> str | None:
    """The logical call this job belongs to, or ``None`` outside a job."""
    ctx = context.current()
    return ctx.call_id if ctx else None

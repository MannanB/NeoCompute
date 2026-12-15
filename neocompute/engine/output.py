"""Showing a remote call's output here while it runs: ``with nc.enable_output(): f.remote()``."""

from __future__ import annotations

import contextlib
import sys
import threading
from collections.abc import Iterator

_lock = threading.Lock()
_depth = 0


@contextlib.contextmanager
def enable_output() -> Iterator[None]:
    """Print what remote calls print, as they print it (polled every ``Config.poll_interval``)."""
    global _depth
    with _lock:
        _depth += 1
    try:
        yield
    finally:
        with _lock:
            _depth -= 1


def enabled() -> bool:
    return _depth > 0


def write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()

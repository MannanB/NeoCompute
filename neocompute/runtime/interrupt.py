"""Stopping cleanly when the machine is taken away.

A spot machine gets a short notice (usually SIGTERM, at best 30 seconds ahead)
and is then gone. The worker runs every call under ``guard``, which turns
that notice into one of two things:

* the function checks for it (``checkpoint.autosave`` or
  ``checkpoint.interrupted``): it is left to reach its next check, save and
  stop. If it has not stopped after ``GRACE`` seconds it is stopped anyway;
* it never checks: ``Interrupted`` is raised in it at once.

Either way the worker then commits the writable volumes and reports the
attempt as interrupted, so the client can move the call elsewhere. Timeouts
and cancellation arrive as SIGTERM too and end the same way; the provider's
status tells them apart.

Some machines announce it over HTTP instead. ``ENV_NOTICE_URL`` names a URL to
poll that answers ``TRUE`` once the machine is being reclaimed (Google Cloud's
metadata server).

Standard library only.
"""

from __future__ import annotations

import os
import signal
import threading
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager

EXIT_INTERRUPTED = 143
"""Exit code of an interrupted attempt (128 + SIGTERM)."""
ENV_NOTICE_URL = "NEOCOMPUTE_NOTICE_URL"
GRACE = 15.0
NOTICE_POLL_SECONDS = 2.0


class Interrupted(BaseException):
    """The machine running this attempt is being taken away. Not an ``Exception``, so ``except Exception``
    does not swallow it; let it propagate."""


class _State:
    def __init__(self) -> None:
        self.pid = os.getpid()
        self.armed = False
        self.requested = False
        self.cooperative = False
        self.forced = False
        self.shields = 0
        self.pending = False
        self.timer: threading.Timer | None = None


_state = _State()


def requested() -> bool:
    """Whether the machine has asked this attempt to stop."""
    return _state.requested


def cooperate() -> None:
    """The function checks for interruption itself: give it ``GRACE`` seconds to reach its next check."""
    _state.cooperative = True


def _raise() -> None:
    raise Interrupted("the machine running this attempt is being taken away")


def _force(state: _State) -> None:
    if state is _state and state.armed:
        state.forced = True
        signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGTERM)


def _on_signal(signum: int, frame: object) -> None:
    if os.getpid() != _state.pid:  # a forked child (a DataLoader worker, say): it must simply die
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
        return
    first, _state.requested = not _state.requested, True
    if first:  # os.write: print is not safe inside a signal handler
        os.write(2, b"[neocompute] asked to stop: saving what can be saved\n")
    if not _state.armed or not (first or _state.forced):
        return  # finishing up already, or the same notice sent twice
    if _state.cooperative and not _state.forced:
        _state.timer = threading.Timer(GRACE, _force, (_state,))
        _state.timer.daemon = True
        _state.timer.start()
    elif _state.shields:
        _state.pending = True
    else:
        _raise()


@contextmanager
def shield() -> Iterator[None]:
    """Don't stop in the middle of this block (a checkpoint being written); stop right after it."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    _state.shields += 1
    try:
        yield
    finally:
        _state.shields -= 1
    if _state.pending and not _state.shields and _state.armed:
        _state.pending = False
        _raise()


def disarm() -> None:
    """The function is done: from here on a notice is noted but interrupts nothing."""
    _state.armed = False
    if _state.timer is not None:
        _state.timer.cancel()


def _watch(url: str, state: _State) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
    while state is _state and state.armed:
        try:
            if opener.open(request, timeout=10).read().strip().upper() == b"TRUE":
                os.kill(os.getpid(), signal.SIGTERM)
                return
        except OSError:
            pass
        time.sleep(NOTICE_POLL_SECONDS)


@contextmanager
def guard() -> Iterator[None]:
    """Handle the stop notice while a call runs. Does nothing outside the main thread, or on Windows,
    where a process can't be asked to stop."""
    global _state
    _state = _State()
    if os.name == "nt" or threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, _on_signal)
    _state.armed = True
    url = os.environ.get(ENV_NOTICE_URL)
    if url:
        threading.Thread(target=_watch, args=(url, _state), name="neocompute-notice", daemon=True).start()
    try:
        yield
    finally:
        disarm()
        signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)

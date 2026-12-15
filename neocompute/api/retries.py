"""Retrying a call whose function raised or timed out."""

from __future__ import annotations

from typing import Any

from neocompute.errors import FunctionTimeoutError, JobCancelledError, RemoteError


class Retries:
    """Run a failed call again: ``@app.function(retries=nc.Retries(max_retries=3, initial_delay=5))``.

    This is about the function failing (it raised, or ran past its timeout). A crashed or lost machine
    is handled separately, by moving the call (``max_attempts``, ``Config.max_preemptions``), and
    doesn't use up retries. The wait before retry ``n`` is
    ``initial_delay * backoff_coefficient ** (n - 1)``, at most ``max_delay``.

    ``retry_on`` limits retries to these exception types (matched against the remote exception, or by
    name for exceptions that could not be sent back). A cancelled call is never retried.
    """

    def __init__(
        self,
        max_retries: int,
        *,
        backoff_coefficient: float = 2.0,
        initial_delay: float = 1.0,
        max_delay: float = 60.0,
        retry_on: tuple[type[BaseException], ...] | type[BaseException] | None = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be 0 or more")
        if backoff_coefficient < 1 or initial_delay < 0 or max_delay < 0:
            raise ValueError("backoff_coefficient must be >= 1, and the delays >= 0")
        self.max_retries = max_retries
        self.backoff_coefficient = backoff_coefficient
        self.initial_delay = initial_delay
        self.max_delay = max_delay
        self.retry_on = (retry_on,) if isinstance(retry_on, type) else tuple(retry_on or ())

    def __repr__(self) -> str:
        return (
            f"Retries(max_retries={self.max_retries}, backoff_coefficient={self.backoff_coefficient}, "
            f"initial_delay={self.initial_delay}, max_delay={self.max_delay})"
        )

    @classmethod
    def coerce(cls, value: Any) -> Retries | None:
        """``None``, a number of retries (1s, 2s, 4s, ... apart) or a ``Retries``."""
        if value is None or isinstance(value, Retries):
            return value
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"retries= takes an int or nc.Retries, not {value!r}")
        return cls(max_retries=value) if value > 0 else None

    def delay(self, retry: int) -> float:
        """Seconds to wait before retry number ``retry`` (1 for the first)."""
        return min(self.max_delay, self.initial_delay * self.backoff_coefficient ** max(0, retry - 1))

    def should_retry(self, error: BaseException) -> bool:
        if isinstance(error, JobCancelledError):
            return False
        if not self.retry_on:
            return True
        if isinstance(error, FunctionTimeoutError):
            return any(t is TimeoutError or issubclass(FunctionTimeoutError, t) for t in self.retry_on)
        if isinstance(error, self.retry_on):
            return True
        if isinstance(error, RemoteError):  # the exception class could not be sent back: match by name
            name = error.exc_type.rsplit(".", 1)[-1]
            return any(t.__name__ == name for t in self.retry_on)
        return False

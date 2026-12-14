"""Exception hierarchy.

Kept free of third-party imports so the worker runtime can use it.

Job failures are split by cause:

* Application failures re-raise the user's own exception (or ``RemoteError``
  when it cannot be reconstructed). Retrying elsewhere will not help.
* ``InfrastructureError``: the environment failed (crash, kill, lost process,
  submission error). Retrying on another provider may help.
  ``PreemptedError`` is the spot-machine case.
* ``FunctionTimeoutError`` and ``JobCancelledError``: the job was stopped.
"""

from __future__ import annotations


class ComputeError(Exception):
    """Base class for all neocompute errors."""


class ConfigError(ComputeError):
    """Invalid or incomplete configuration."""


class UnsupportedCapabilityError(ComputeError):
    """The workload needs a feature the selected provider does not support."""


class NoEligibleOfferError(ComputeError):
    """No compute offer satisfies the resource and cost requirements."""


class JobNotFoundError(ComputeError):
    """No job with the given id is recorded in local state."""


class JobError(ComputeError):
    """A submitted job did not produce a result."""

    def __init__(self, message: str, *, job_id: str | None = None) -> None:
        super().__init__(message)
        self.job_id = job_id


class InfrastructureError(JobError):
    """The compute environment failed; the job may succeed elsewhere."""


class PreemptedError(InfrastructureError):
    """The spot machine was taken back, and the call ran out of ways to continue."""


class FunctionTimeoutError(JobError):
    """The job exceeded its timeout."""


class JobCancelledError(JobError):
    """The job was cancelled."""


class RemoteError(JobError):
    """An application exception that could not be reconstructed locally."""

    def __init__(
        self,
        message: str,
        *,
        exc_type: str,
        remote_traceback: str,
        job_id: str | None = None,
    ) -> None:
        super().__init__(message, job_id=job_id)
        self.exc_type = exc_type
        self.remote_traceback = remote_traceback

    def __str__(self) -> str:
        return f"{self.args[0]}\n\nRemote traceback:\n{self.remote_traceback}"

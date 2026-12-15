"""Modal's exception names, mapped to neocompute's."""

from __future__ import annotations

from neocompute.errors import (
    ComputeError,
    ConfigError,
    FunctionTimeoutError,
    InfrastructureError,
    JobCancelledError,
    JobNotFoundError,
    RemoteError,
)

Error = ComputeError
InvalidError = ConfigError
NotFoundError = JobNotFoundError
InputCancellation = JobCancelledError
FunctionTimeoutError = FunctionTimeoutError  # noqa: PLW0127 - re-exported under Modal's name
TimeoutError = FunctionTimeoutError  # noqa: A001
RemoteError = RemoteError  # noqa: PLW0127
ExecutionError = RemoteError
InternalFailure = InfrastructureError
OutputExpiredError = JobNotFoundError


class DeprecationError(ComputeError):
    pass

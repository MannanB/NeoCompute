"""Job identity and status."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class JobState(str, Enum):
    SUBMITTING = "submitting"
    """Recorded locally; the provider has not confirmed the submission."""
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED)


class FailureKind(str, Enum):
    APPLICATION = "application"
    """The workload itself failed. Retrying elsewhere will not help."""
    INFRASTRUCTURE = "infrastructure"
    """The environment failed. Retrying elsewhere may help."""
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class JobStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: JobState
    failure: FailureKind | None = None
    exit_code: int | None = None
    message: str | None = None
    runtime_seconds: float | None = None
    """Billable running time, when the provider reports it."""
    min_runtime_seconds: float | None = None
    """A lower bound on running time (e.g. the last log timestamp), used when ``runtime_seconds`` is unknown,
    so that time spent queued isn't counted even if the job was never seen running."""


def new_job_id() -> str:
    return f"job-{uuid.uuid4().hex[:16]}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class JobHandle(BaseModel):
    """A serializable reference to a submitted workload.

    ``data`` holds whatever the provider needs to find the job again,
    for example a process id or a remote job name.
    """

    model_config = ConfigDict(frozen=True)

    job_id: str
    provider: str
    provider_job_id: str
    function: str | None = None
    submitted_at: datetime = Field(default_factory=_now)
    data: dict[str, Any] = Field(default_factory=dict)

    def to_json(self) -> str:
        return self.model_dump_json()

    @classmethod
    def from_json(cls, raw: str) -> JobHandle:
        return cls.model_validate_json(raw)

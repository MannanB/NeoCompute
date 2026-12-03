"""SQLite persistence for jobs and their provider handles.

A job is recorded as ``submitting`` before the provider is called, so a
crash between submission and recording leaves a visible row instead of an
untracked resource.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel

from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.errors import JobNotFoundError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id      TEXT PRIMARY KEY,
    function    TEXT,
    provider    TEXT NOT NULL,
    state       TEXT NOT NULL,
    failure     TEXT,
    exit_code   INTEGER,
    message     TEXT,
    handle      TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
"""


class JobRecord(BaseModel):
    job_id: str
    function: str | None
    provider: str
    state: JobState
    failure: FailureKind | None
    exit_code: int | None
    message: str | None
    handle: JobHandle | None
    created_at: datetime
    updated_at: datetime


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def create_job(self, job_id: str, *, provider: str, function: str | None) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, function, provider, state, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, function, provider, JobState.SUBMITTING.value, now, now),
            )

    def mark_submitted(self, job_id: str, handle: JobHandle) -> None:
        self._update(job_id, state=JobState.PENDING.value, handle=handle.to_json())

    def update_status(self, job_id: str, status: JobStatus) -> None:
        self._update(
            job_id,
            state=status.state.value,
            failure=status.failure.value if status.failure else None,
            exit_code=status.exit_code,
            message=status.message,
        )

    def _update(self, job_id: str, **fields: object) -> None:
        fields["updated_at"] = _now()
        columns = ", ".join(f"{name} = ?" for name in fields)
        with self._connect() as conn:
            cursor = conn.execute(f"UPDATE jobs SET {columns} WHERE job_id = ?", (*fields.values(), job_id))
        if cursor.rowcount == 0:
            raise JobNotFoundError(job_id)

    def get_job(self, job_id: str) -> JobRecord:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFoundError(job_id)
        return _record(row)

    def list_jobs(self, *, state: JobState | None = None, limit: int = 100) -> list[JobRecord]:
        query, params = "SELECT * FROM jobs", []
        if state is not None:
            query += " WHERE state = ?"
            params.append(state.value)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [_record(row) for row in conn.execute(query, params)]


def _record(row: sqlite3.Row) -> JobRecord:
    data = dict(row)
    data["handle"] = JobHandle.from_json(data["handle"]) if data["handle"] else None
    return JobRecord.model_validate(data)


_stores: dict[Path, StateStore] = {}
_stores_lock = threading.Lock()


def get_store(state_dir: Path) -> StateStore:
    path = Path(state_dir) / "state.db"
    with _stores_lock:
        if path not in _stores:
            _stores[path] = StateStore(path)
        return _stores[path]

"""SQLite persistence for jobs, provider handles and quota usage.

A job is recorded as ``submitting`` before the provider is called, so a
crash between submission and recording leaves a visible row instead of an
untracked resource.

Quota accounting per job: ``quota_rate`` is units per hour (GPU hours or
USD), ``reserved`` is the rate times the timeout (held while the job may
still run), and ``consumed`` is the rate times the measured runtime, set
once when the job is first seen finished.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel

from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import ComputeOffer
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
CREATE TABLE IF NOT EXISTS volume_copies (
    key         TEXT NOT NULL,
    provider    TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (key, provider)
);
"""

# Columns added after the first schema; applied to older databases on open.
_ADDED_COLUMNS = {
    "offer": "TEXT",
    "timeout": "INTEGER",
    "quota_name": "TEXT",
    "quota_rate": "REAL NOT NULL DEFAULT 0",
    "reserved": "REAL NOT NULL DEFAULT 0",
    "consumed": "REAL",
    "runtime_seconds": "REAL",
    "finished_at": "TEXT",
    "call_id": "TEXT",
    "attempt": "INTEGER NOT NULL DEFAULT 1",
    "volumes_rw": "TEXT",  # no longer used; kept so older databases open unchanged
    "started_at": "TEXT",
}

_ACTIVE_STATES = (JobState.SUBMITTING.value, JobState.PENDING.value, JobState.RUNNING.value)
_STALE_GRACE = timedelta(minutes=30)


class JobRecord(BaseModel):
    job_id: str
    function: str | None
    provider: str
    state: JobState
    failure: FailureKind | None
    exit_code: int | None
    message: str | None
    handle: JobHandle | None
    offer: ComputeOffer | None = None
    timeout: int | None = None
    quota_name: str | None = None
    quota_rate: float = 0.0
    reserved: float = 0.0
    consumed: float | None = None
    runtime_seconds: float | None = None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None
    started_at: datetime | None = None
    """When a provider first reported the job running; ``None`` while queued, or if never seen running."""
    call_id: str | None = None
    attempt: int = 1


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
            for column, decl in _ADDED_COLUMNS.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {decl}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def create_job(
        self,
        job_id: str,
        *,
        provider: str,
        function: str | None,
        offer: ComputeOffer | None = None,
        timeout: int | None = None,
        quota_name: str | None = None,
        quota_rate: float = 0.0,
        call_id: str | None = None,
        attempt: int = 1,
    ) -> None:
        now = _iso(_utcnow())
        reserved = quota_rate * (timeout or 0) / 3600
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, function, provider, state, offer, timeout, quota_name, quota_rate,"
                " reserved, call_id, attempt, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    function,
                    provider,
                    JobState.SUBMITTING.value,
                    offer.model_dump_json() if offer else None,
                    timeout,
                    quota_name,
                    quota_rate,
                    reserved,
                    call_id or job_id,
                    attempt,
                    now,
                    now,
                ),
            )

    def mark_submitted(self, job_id: str, handle: JobHandle) -> None:
        self._update(job_id, state=JobState.PENDING.value, handle=handle.to_json())

    def update_status(self, job_id: str, status: JobStatus) -> None:
        fields: dict[str, object] = {
            "state": status.state.value,
            "failure": status.failure.value if status.failure else None,
            "exit_code": status.exit_code,
            "message": status.message,
        }
        if status.state is JobState.RUNNING:
            record = self.get_job(job_id)
            if record.started_at is None:
                fields["started_at"] = _iso(_utcnow())
        if status.state.is_terminal:
            record = self.get_job(job_id)
            if record.finished_at is None:
                now = _utcnow()
                runtime = status.runtime_seconds
                if runtime is None:
                    # Unknown: count from when the job was first seen running (or the provider's lower
                    # bound, if larger), so time spent in a provider's queue (Kaggle) isn't counted.
                    # Known neither: from creation, which includes queueing.
                    seen = (now - record.started_at).total_seconds() if record.started_at else None
                    known = [v for v in (seen, status.min_runtime_seconds) if v is not None]
                    runtime = max(known) if known else (now - record.created_at).total_seconds()
                if record.timeout:
                    runtime = min(runtime, float(record.timeout))
                fields["runtime_seconds"] = runtime
                fields["consumed"] = record.quota_rate * runtime / 3600
                fields["finished_at"] = _iso(now)
        self._update(job_id, **fields)

    def _update(self, job_id: str, **fields: object) -> None:
        fields["updated_at"] = _iso(_utcnow())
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

    def list_jobs(
        self,
        *,
        state: JobState | None = None,
        provider: str | None = None,
        function: str | None = None,
        limit: int = 100,
    ) -> list[JobRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if function is not None:
            clauses.append("function = ?")
            params.append(function)
        if state is not None:
            clauses.append("state = ?")
            params.append(state.value)
        if provider is not None:
            clauses.append("provider = ?")
            params.append(provider)
        query = "SELECT * FROM jobs" + (f" WHERE {' AND '.join(clauses)}" if clauses else "")
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [_record(row) for row in conn.execute(query, params)]

    def call_jobs(self, call_id: str) -> list[JobRecord]:
        """Every attempt of a call, oldest first."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE call_id = ? ORDER BY attempt, created_at", (call_id,))
            return [_record(row) for row in rows]

    def delete_job(self, job_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))

    def all_unfinished(self) -> list[JobRecord]:
        query = f"SELECT * FROM jobs WHERE state IN ({','.join('?' * len(_ACTIVE_STATES))}) ORDER BY created_at"
        with self._connect() as conn:
            return [_record(row) for row in conn.execute(query, _ACTIVE_STATES)]

    def record_volume_copies(self, keys: list[str], provider: str) -> None:
        """Note that ``provider`` now keeps these volumes (source builds, writable copies)."""
        now = _iso(_utcnow())
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO volume_copies (key, provider, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key, provider) DO UPDATE SET updated_at = excluded.updated_at",
                [(k, provider, now) for k in keys],
            )

    def volume_copies(self, keys: list[str]) -> dict[str, set[str]]:
        """key -> providers known to keep it."""
        if not keys:
            return {}
        query = f"SELECT key, provider FROM volume_copies WHERE key IN ({','.join('?' * len(keys))})"
        found: dict[str, set[str]] = {}
        with self._connect() as conn:
            for row in conn.execute(query, keys):
                found.setdefault(row["key"], set()).add(row["provider"])
        return found

    # Scheduling and quota queries

    def _unfinished(self, provider: str, quota_name: str | None = None) -> list[JobRecord]:
        query = f"SELECT * FROM jobs WHERE provider = ? AND state IN ({','.join('?' * len(_ACTIVE_STATES))})"
        params: list[object] = [provider, *_ACTIVE_STATES]
        if quota_name is not None:
            query += " AND quota_name = ?"
            params.append(quota_name)
        with self._connect() as conn:
            return [_record(row) for row in conn.execute(query, params)]

    def unfinished_jobs(self, provider: str) -> list[JobRecord]:
        return self._unfinished(provider)

    @staticmethod
    def _may_be_running(record: JobRecord, now: datetime) -> bool:
        if record.timeout is None:
            return True
        return record.created_at + timedelta(seconds=record.timeout) + _STALE_GRACE > now

    def active_count(self, provider: str) -> int:
        """Unfinished jobs on ``provider`` that may still be running."""
        now = _utcnow()
        return sum(1 for r in self._unfinished(provider) if self._may_be_running(r, now))

    def quota_reserved(self, provider: str, quota_name: str) -> float:
        """Units held by unfinished jobs that may still be running."""
        now = _utcnow()
        return sum(r.reserved for r in self._unfinished(provider, quota_name) if self._may_be_running(r, now))

    def quota_consumed(self, provider: str, quota_name: str, since: datetime | None) -> float:
        """Units used since ``since``: finished jobs, plus abandoned jobs counted at their full reservation."""
        now = _utcnow()
        query = "SELECT COALESCE(SUM(consumed), 0) FROM jobs WHERE provider = ? AND quota_name = ? AND finished_at IS NOT NULL"
        params: list[object] = [provider, quota_name]
        if since is not None:
            query += " AND finished_at >= ?"
            params.append(_iso(since))
        with self._connect() as conn:
            total = float(conn.execute(query, params).fetchone()[0])
        for record in self._unfinished(provider, quota_name):
            if not self._may_be_running(record, now) and (since is None or record.created_at >= since):
                total += record.reserved
        return total


def _record(row: sqlite3.Row) -> JobRecord:
    data = dict(row)
    data["handle"] = JobHandle.from_json(data["handle"]) if data["handle"] else None
    data["offer"] = ComputeOffer.model_validate_json(data["offer"]) if data.get("offer") else None
    return JobRecord.model_validate(data)


_stores: dict[Path, StateStore] = {}
_stores_lock = threading.Lock()


def get_store(state_dir: Path) -> StateStore:
    path = Path(state_dir) / "state.db"
    with _stores_lock:
        if path not in _stores:
            _stores[path] = StateStore(path)
        return _stores[path]

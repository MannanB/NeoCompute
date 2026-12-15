"""One submitted call: waiting for it, reading its outcome, and moving it when its machine is lost."""

from __future__ import annotations

import asyncio
import json
import logging
import pickle
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from neocompute._aio import with_aio, with_aio_static
from neocompute._sync import run_sync
from neocompute.config import get_config
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.state import StateStore
from neocompute.core.workload import Workload
from neocompute.engine import jobcontext, output
from neocompute.engine.scheduler import get_scheduler
from neocompute.errors import (
    FunctionTimeoutError,
    InfrastructureError,
    JobCancelledError,
    JobNotFoundError,
    NoEligibleOfferError,
    PreemptedError,
    RemoteError,
    UnsupportedCapabilityError,
)
from neocompute.providers import get_provider
from neocompute.providers.base import Provider
from neocompute.runtime import serialization
from neocompute.runtime.worker import RESULT_FILE

if TYPE_CHECKING:
    from neocompute.api.retries import Retries

R = TypeVar("R")

_LOG_TAIL_LINES = 30
RECOVERY_DELAY, RECOVERY_MAX_DELAY = 15.0, 120.0
"""Seconds between tries to place a call that lost its spot machine, first and longest."""

log = logging.getLogger("neocompute")


def spot_allowed(workload: Workload) -> bool | str:
    spot = workload.resources.spot
    return get_config().spot if spot is None else spot


def call_file(call_id: str) -> Path:
    """What is needed to move a call to another machine. It exists while the call can still resume."""
    return Path(get_config().state_dir) / "calls" / f"{call_id}.pkl"


def save_call(
    call_id: str,
    workload: Workload,
    provider: str | None,
    max_attempts: int,
    retries: Retries | None = None,
    secret_names: tuple[str, ...] = (),
) -> None:
    """Keep what failover and retries need, so a new process can still move the call.

    Secret values are not written: only the names of named secrets, looked up again when needed.
    """
    if max_attempts <= 1 and not spot_allowed(workload) and retries is None:
        return
    path = call_file(call_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "workload": workload.model_copy(update={"secrets": {}}),
        "provider": provider,
        "max_attempts": max_attempts,
        "retries": retries,
        "secret_names": list(secret_names),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(data))
    tmp.replace(path)


def load_call(call_id: str) -> dict[str, Any] | None:
    try:
        data = pickle.loads(call_file(call_id).read_bytes())
    except FileNotFoundError:
        return None
    names = data.get("secret_names") or []
    if names and data.get("workload") is not None:
        from neocompute.api.secret import Secret, merge

        try:
            values = merge(Secret.from_name(n) for n in names)
        except Exception as exc:  # the call can still be waited for; moving it would lack the secret
            log.warning("Call %s: could not read its secrets again (%s)", call_id, exc)
        else:
            data["workload"] = data["workload"].model_copy(update={"secrets": values})
    return data


def application_error(result: dict[str, Any], job_id: str) -> BaseException:
    """The exception a failed call raised, rebuilt from its result (or a ``RemoteError`` describing it)."""
    note = f"Remote traceback (job {job_id}, stage {result['stage']}):\n{result['traceback']}"
    exc: BaseException | None = None
    if result.get("exception") is not None:
        try:
            exc = serialization.loads(result["exception"])
        except Exception:
            exc = None
    if not isinstance(exc, BaseException):
        return RemoteError(
            f"{result['exc_type']}: {result['message']}",
            exc_type=result["exc_type"],
            remote_traceback=result["traceback"],
            job_id=job_id,
        )
    exc.add_note(note)
    return exc


class FunctionCall(Generic[R]):
    """A submitted function call, like a future. Rebuild one later with ``FunctionCall.from_id``.

    A call may take several attempts: after an infrastructure failure it is
    resubmitted to another offer (see ``Config.max_attempts``), and after
    losing a spot machine to the best one left (``Config.max_preemptions``). ``call_id``
    stays the same across attempts; ``job_id`` names the current attempt.
    """

    def __init__(
        self,
        handle: JobHandle,
        provider: Provider,
        store: StateStore,
        *,
        call_id: str | None = None,
        workload: Workload | None = None,
        provider_spec: str | None = None,
        max_attempts: int = 1,
        attempt: int = 1,
        retries: Retries | None = None,
    ) -> None:
        self.handle = handle
        self._provider = provider
        self._store = store
        self.call_id = call_id or handle.job_id
        self._workload = workload
        self._provider_spec = provider_spec
        self.max_attempts = max_attempts
        self.attempt = attempt
        self.retries = retries
        self._outcome: tuple[bool, Any] | None = None
        self._checkpointed = False

    @property
    def job_id(self) -> str:
        return self.handle.job_id

    def __repr__(self) -> str:
        return f"FunctionCall(call_id={self.call_id!r}, job_id={self.job_id!r}, provider={self.handle.provider!r})"

    @classmethod
    def from_id(cls, call_or_job_id: str) -> FunctionCall[Any]:
        """Reattach to a call by its call id (its latest attempt) or by one job id."""
        scheduler = get_scheduler()
        store = scheduler.store
        if call_or_job_id.startswith("call-"):
            attempts = store.call_jobs(call_or_job_id)
            if not attempts:
                raise JobNotFoundError(call_or_job_id)
            # A submission nobody accepted is not an attempt to wait for: take the last one that started.
            record = next((r for r in reversed(attempts) if r.handle is not None), attempts[-1])
        else:
            record = store.get_job(call_or_job_id)
        if record.handle is None:
            raise JobNotFoundError(
                f"Job {record.job_id} was never confirmed as submitted (state: {record.state.value})"
            )
        call_id = record.call_id or record.job_id
        saved = load_call(call_id) or {}
        return cls(
            record.handle,
            get_provider(record.handle.provider, scheduler.config),
            store,
            call_id=call_id,
            workload=saved.get("workload"),
            provider_spec=saved.get("provider"),
            max_attempts=saved.get("max_attempts", 1),
            attempt=record.attempt,
            retries=saved.get("retries"),
        )

    async def get_async(self, timeout: float | None = None) -> R:
        """Wait for the result. Re-raises the function's exception if it failed.

        ``timeout`` limits only how long this call waits; the job keeps running.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while self._outcome is None:
            left = None if deadline is None else max(0.0, deadline - time.monotonic())
            status = await self._wait(left)
            if not status.state.is_terminal:
                raise TimeoutError(f"Job {self.job_id} still {status.state.value} after {timeout}s")
            outcome = await self._resolve(status)
            if not outcome[0] and isinstance(outcome[1], InfrastructureError) and await self._failover(outcome[1], deadline):
                continue
            if not outcome[0] and not isinstance(outcome[1], InfrastructureError) and await self._retry(outcome[1], deadline):
                continue
            self._outcome = outcome
            await self._finish(outcome)
        ok, value = self._outcome
        if ok:
            return value
        raise value

    @with_aio("get_async")
    def get(self, timeout: float | None = None) -> R:
        return run_sync(self.get_async(timeout))

    async def _wait(self, timeout: float | None) -> JobStatus:
        """Wait for the current attempt to end, printing its output meanwhile if ``enable_output`` is on."""
        poll = get_config().poll_interval
        if not output.enabled():
            return await self._provider.wait(self.handle, timeout=timeout, poll_interval=poll)
        shown = 0

        async def show() -> None:
            nonlocal shown
            try:
                text = await self._provider.logs(self.handle)
            except Exception:
                return
            if len(text) > shown:
                output.write(text[shown:])
                shown = len(text)

        waiter = asyncio.ensure_future(self._provider.wait(self.handle, timeout=timeout, poll_interval=poll))
        try:
            while not waiter.done():
                await show()
                await asyncio.wait({waiter}, timeout=max(poll, 0.5))
            await show()
            return waiter.result()
        finally:
            waiter.cancel()

    @staticmethod
    async def gather_async(*calls: FunctionCall[Any]) -> list[Any]:
        """Wait for every call; on the first failure the others are cancelled and the error is raised."""
        tasks = [asyncio.ensure_future(c.get_async()) for c in calls]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*(c.cancel_async() for c in calls), return_exceptions=True)
            raise

    @with_aio_static(gather_async)
    def gather(*calls: FunctionCall[Any]) -> list[Any]:
        """The results of ``calls``, in order: ``FunctionCall.gather(a.spawn(1), b.spawn(2))``."""
        return run_sync(FunctionCall.gather_async(*calls))

    async def _retry(self, error: BaseException, deadline: float | None) -> bool:
        """Run the call again after the function raised or timed out, if its ``Retries`` allow."""
        if self.retries is None or self._workload is None or not self.retries.should_retry(error):
            return False
        used = len(
            {
                r.attempt
                for r in self._store.call_jobs(self.call_id)
                if r.handle is not None and r.failure in (FailureKind.APPLICATION, FailureKind.TIMEOUT)
            }
        )
        if used > self.retries.max_retries:
            error.add_note(f"Gave up after {self.retries.max_retries} retries")
            return False
        delay = self.retries.delay(used)
        if deadline is not None and time.monotonic() + delay >= deadline:
            return False
        log.warning(
            "Call %s: attempt %d failed (%s); retry %d of %d in %.0fs",
            self.call_id,
            self.attempt,
            f"{type(error).__name__}: {str(error).splitlines()[0] if str(error) else ''}",
            used,
            self.retries.max_retries,
            delay,
        )
        await asyncio.sleep(delay)
        provider, handle = await get_scheduler().submit(
            self._workload, provider=self._provider_spec, call_id=self.call_id, attempt=self.attempt + 1
        )
        self.handle, self._provider = handle, provider
        self.attempt += 1
        return True

    async def _failover(self, error: InfrastructureError, deadline: float | None = None) -> bool:
        """Resubmit after an infrastructure failure, avoiding every offer that failed this call.

        A spot machine being taken back is not a failure of the offer or the call: it has its own budget,
        the offer stays eligible (the scheduler ranks it lower for a while), and if nothing can take the
        call right now this keeps looking for ``Config.spot_wait`` seconds.
        """
        if self._workload is None:
            return False
        config, workload = get_config(), self._workload
        jobs = self._store.call_jobs(self.call_id)
        preemptions = sum(r.failure is FailureKind.PREEMPTED for r in jobs)
        preempted = isinstance(error, PreemptedError)
        retried = len(
            {r.attempt for r in jobs if r.handle is not None and r.failure in (FailureKind.APPLICATION, FailureKind.TIMEOUT)}
        )
        if not preempted and self.attempt - preemptions - retried >= self.max_attempts:
            return False
        spot = spot_allowed(workload)
        if spot and preemptions > config.max_preemptions:
            if spot == "only":
                error.add_note(f"Taken back {preemptions} times (max_preemptions is {config.max_preemptions}), and spot=\"only\"")
                return False
            workload = workload.model_copy(update={"resources": workload.resources.model_copy(update={"spot": False})})
        exclude = {
            (r.provider, r.offer.name)
            for r in jobs
            if r.offer is not None
            and r.failure is not FailureKind.PREEMPTED
            # an offer that merely had no machine free may have one by now
            and not (preempted and r.handle is None)
        }
        give_up = time.monotonic() + (config.spot_wait if preempted else 0.0)
        delay = RECOVERY_DELAY
        while True:
            try:
                provider, handle = await get_scheduler().submit(
                    workload,
                    provider=self._provider_spec,
                    call_id=self.call_id,
                    attempt=self.attempt + 1,
                    exclude=exclude,
                )
                break
            except (NoEligibleOfferError, UnsupportedCapabilityError, InfrastructureError) as exc:
                now = time.monotonic()
                if now >= give_up or isinstance(exc, UnsupportedCapabilityError):
                    limit = f" of {self.max_attempts}" if not preempted else ""
                    error.add_note(f"No failover after attempt {self.attempt}{limit}: {exc}")
                    return False
                if deadline is not None and now >= deadline:
                    raise TimeoutError(f"Call {self.call_id} lost its spot machine and is waiting for another: {exc}") from None
                wait = min(delay, give_up - now, *([deadline - now] if deadline is not None else []))
                log.warning("Call %s lost its spot machine and nothing can take it now; trying again in %.0fs", self.call_id, wait)
                await asyncio.sleep(wait)
                delay = min(delay * 2, RECOVERY_MAX_DELAY)
        log.warning(
            "Call %s: attempt %d on %s %s (%s); attempt %d submitted as %s on %s",
            self.call_id,
            self.attempt,
            self.handle.provider,
            "was taken back" if preempted else "failed",
            str(error).splitlines()[0],
            self.attempt + 1,
            handle.job_id,
            handle.provider,
        )
        self.handle, self._provider = handle, provider
        self.attempt += 1
        return True

    async def _finish(self, outcome: tuple[bool, Any]) -> None:
        call_file(self.call_id).unlink(missing_ok=True)
        config = get_config()
        if outcome[0] and self._workload is not None:
            keys = jobcontext.volume_keys(self._workload)
            try:
                if keys and await self._provider.store() is not None:
                    self._store.record_volume_copies(keys, self._provider.name)
            except Exception as exc:
                log.debug("Could not record volumes kept by %s: %s", self._provider.name, exc)
        if outcome[0] and self._checkpointed and not config.keep_checkpoints:
            try:
                await jobcontext.delete_checkpoints(config, self.call_id)
            except Exception as exc:
                log.debug("Could not delete checkpoints of %s: %s", self.call_id, exc)

    async def _resolve(self, status: JobStatus) -> tuple[bool, Any]:
        outputs: dict[str, bytes] = {}
        if status.state in (JobState.SUCCEEDED, JobState.FAILED):
            outputs = await self._provider.fetch_outputs(self.handle, [RESULT_FILE])
        raw = outputs.get(RESULT_FILE)
        result = serialization.loads(raw) if raw is not None else None
        self._checkpointed = bool(result and result.get("checkpointed"))

        # The machine asked the job to stop: a spot machine taken back, a timeout, or a shutdown.
        interrupted = bool(result and not result["ok"] and result["stage"] == "interrupted")
        if interrupted:
            result = None

        if status.state is JobState.CANCELLED:
            outcome: tuple[bool, Any] = (False, JobCancelledError(f"Job {self.job_id} was cancelled", job_id=self.job_id))
        elif result is not None and result["ok"] and (status.state is JobState.SUCCEEDED or status.failure is FailureKind.PREEMPTED):
            # A spot machine taken back after the result was delivered changes nothing.
            status = status.model_copy(update={"state": JobState.SUCCEEDED, "failure": None})
            outcome = (True, result["value"])
        elif result is not None and not result["ok"] and result["stage"] == "prepare":
            # The environment could not be set up (e.g. a mount could not be placed).
            status = status.model_copy(update={"state": JobState.FAILED, "failure": FailureKind.INFRASTRUCTURE})
            outcome = (
                False,
                InfrastructureError(
                    f"Job {self.job_id} could not prepare its environment: {result['exc_type']}: {result['message']}\n"
                    f"{result['traceback']}",
                    job_id=self.job_id,
                ),
            )
        elif result is not None and not result["ok"]:
            status = status.model_copy(update={"state": JobState.FAILED, "failure": FailureKind.APPLICATION})
            outcome = (False, self._application_error(result))
        elif status.failure is FailureKind.TIMEOUT:
            outcome = (False, FunctionTimeoutError(f"Job {self.job_id} timed out", job_id=self.job_id))
        else:
            # The worker never wrote a result: crash, kill, OOM, a broken environment or a lost machine.
            offer = self._store.get_job(self.job_id).offer
            preempted = status.failure is FailureKind.PREEMPTED or (interrupted and offer is not None and offer.spot)
            kind = FailureKind.PREEMPTED if preempted else FailureKind.INFRASTRUCTURE
            status = status.model_copy(update={"state": JobState.FAILED, "failure": kind})
            tail = "\n".join((await self._provider.logs(self.handle)).splitlines()[-_LOG_TAIL_LINES:])
            detail = status.message or f"exit code {status.exit_code}"
            what = "lost its spot machine" if preempted else "was stopped by its machine" if interrupted else "ended without a result"
            outcome = (
                False,
                (PreemptedError if preempted else InfrastructureError)(
                    f"Job {self.job_id} on {self.handle.provider!r} {what} ({detail}).\n"
                    f"Last log lines:\n{tail}",
                    job_id=self.job_id,
                ),
            )
        self._store.update_status(self.job_id, status)
        return outcome

    def _application_error(self, result: dict[str, Any]) -> BaseException:
        return application_error(result, self.job_id)

    async def status_async(self) -> JobStatus:
        return await self._provider.status(self.handle)

    @with_aio("status_async")
    def status(self) -> JobStatus:
        return run_sync(self.status_async())

    async def cancel_async(self) -> None:
        await self._provider.cancel(self.handle)
        status = await self._provider.status(self.handle)
        self._store.update_status(self.job_id, status)

    @with_aio("cancel_async")
    def cancel(self, terminate_containers: bool = True) -> None:
        """Stop the call (``terminate_containers`` is accepted for Modal compatibility: it always stops)."""
        run_sync(self.cancel_async())

    async def logs_async(self) -> str:
        return await self._provider.logs(self.handle)

    @with_aio("logs_async")
    def logs(self) -> str:
        return run_sync(self.logs_async())

    async def tunnels_async(self, timeout: float | None = 300.0) -> dict[int, Any]:
        """Ports the job forwarded with ``nc.forward`` (port -> ``Tunnel``). Waits for at least one,
        until ``timeout``; raises the call's error if it ends first."""
        from neocompute.runtime.tunnel import Tunnel

        home = jobcontext.home_storage(get_config())
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            found: dict[int, Tunnel] = {}
            for key in await home.list(f"tunnels/{self.call_id}"):
                try:
                    record = json.loads(await home.get(key))
                except (FileNotFoundError, ValueError):
                    continue
                found[int(record["port"])] = Tunnel(url=record["url"], port=int(record["port"]))
            if found:
                return found
            status = await self.status_async()
            if status.state.is_terminal:
                await self.get_async()
                raise RuntimeError(f"Call {self.call_id} ended without forwarding a port")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"Call {self.call_id} forwarded no port within {timeout}s")
            await asyncio.sleep(min(get_config().poll_interval * 2, 2.0))

    @with_aio("tunnels_async")
    def tunnels(self, timeout: float | None = 300.0) -> dict[int, Any]:
        return run_sync(self.tunnels_async(timeout))

    async def get_web_url_async(self, timeout: float | None = 300.0) -> str:
        tunnels = await self.tunnels_async(timeout)
        return str(tunnels[min(tunnels)].url)

    @with_aio("get_web_url_async")
    def get_web_url(self, timeout: float | None = 300.0) -> str:
        """The public address of a web endpoint call (``@app.web_server``, ``@app.asgi_app``, ``nc.forward``)."""
        return run_sync(self.get_web_url_async(timeout))

    @property
    def object_id(self) -> str:
        """The call id, under Modal's name for it."""
        return self.call_id

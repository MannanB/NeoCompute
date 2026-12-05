"""Google Colab provider: paid Colab runtimes driven by the official Colab CLI.

Colab's FAQ restricts remote control, UI-less use and "running distributed
computing workers" only on runtimes "running free of charge, without a
positive Colab compute unit balance"; a paid plan or a positive compute unit
balance removes those restrictions. So this provider runs jobs **only while
the account has compute units to pay for them**, and never on a free
runtime:

* the balance comes from Colab itself (``colab usage``) and is read again
  right before each job starts;
* a job starts only if the balance covers its full timeout at the
  runtime's rate (``QuotaPolicy.hard``: with or without ``free_only``), so
  the account cannot drop to the free tier mid-job because of neocompute;
* with no units, or a balance that cannot be read, every offer is
  unavailable.

Compute units are prepaid (about $0.10 each), so offers are priced in USD and
drawn from a ``colab_compute_units`` allowance. Colab does not publish how
many units an hour each runtime uses. The defaults in ``RUNTIMES`` are
measured figures rounded up; once a job runs alone, the rate Colab reports is
recorded and used whenever it is higher than the configured one.

Each job gets its own runtime (``colab new``), which is stopped (``colab
stop``) as soon as the client sees the job end, on cancel and on cleanup. The
job runs as a detached process under ``timeout``; ``uv`` installs the requested
Python. The CLI's session state is kept in this provider's directory, apart
from your own sessions. Secrets reach the runtime with ``colab upload``, never
inside executed code (the CLI writes executed code to its history).

A runtime bills while it exists. If no client polls after the job ends, it
keeps billing until ``ncpt cleanup`` (or ``colab stop``) stops it or
Colab reclaims it.

Requires the Colab CLI (``uv tool install google-colab-cli``, Python 3.12+,
Linux or macOS), signed in to the account. Options: ``binary`` ("colab"),
``auth`` (passed as ``--auth``: "oauth2" or "adc"), ``runtimes`` (default all),
``units_per_hour`` (runtime -> units, replaces the defaults), ``usd_per_unit``
(0.1), ``max_concurrency`` (2), ``workdir`` ("/content/neocompute").
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers.base import Provider
from neocompute.runtime import bootstrap
from neocompute.storage import ArtifactStore, Storage, open_storage

if TYPE_CHECKING:
    from neocompute.config import Config

QUOTA_NAME = "colab_compute_units"
MARKER = "NEOCOMPUTE-COLAB:"
MAX_TIMEOUT = 24 * 3600  # Colab's longest runtime lifetime (Pro+)
_BALANCE_TTL = 60.0
_DENIED_TTL = 86400.0  # how long a runtime the account is not entitled to stays hidden
_LOG_CHARS = 1_000_000


@dataclass(frozen=True)
class Runtime:
    gpu_flag: str | None
    gpu: str | None
    vram_gb: float
    cpu: float
    memory_gb: float
    units_per_hour: float


# Colab does not document machine shapes or unit rates; shapes are the smallest
# seen, rates are user measurements (late 2026) rounded up.
RUNTIMES: dict[str, Runtime] = {
    "cpu": Runtime(None, None, 0, 2, 12, 0.1),
    "t4": Runtime("T4", "T4", 15, 2, 12, 1.5),
    "l4": Runtime("L4", "L4", 22, 8, 50, 2.0),
    "g4": Runtime("G4", "RTX PRO 6000", 96, 8, 48, 10.0),
    "a100": Runtime("A100", "A100", 40, 12, 80, 9.0),
    "h100": Runtime("H100", "H100", 80, 12, 80, 20.0),
}


class SessionLostError(InfrastructureError):
    """The runtime is gone (stopped, reclaimed or never created)."""


class NotEntitledError(InfrastructureError):
    """The account cannot allocate this runtime (plan or quota)."""


def run_script(timeout: int, python_version: str, requirements: Iterable[str] = ()) -> str:
    """Shell script that runs ``bootstrap.py`` next to it and records the exit code."""
    return (
        'cd "$(dirname "$0")"\n'
        "if command -v uv >/dev/null 2>&1; then UV=uv; "
        "else python3 -m pip install -q uv && UV='python3 -m uv'; fi\n"
        f"timeout --signal=TERM --kill-after=30 {int(timeout)} "
        f"$UV run --no-project --python {python_version}{bootstrap.uv_with(requirements)} python bootstrap.py\n"
        "echo $? > exit_code.tmp && mv exit_code.tmp exit_code\n"
    )


def _cell(body: str, **values: Any) -> str:
    """Python source for the runtime's kernel, with ``values`` bound as JSON literals."""
    head = "import json\n" + "".join(f"{k} = json.loads({json.dumps(json.dumps(v))})\n" for k, v in values.items())
    return head + body


_PREPARE = """
import base64, os
os.makedirs(job_dir, exist_ok=True)
for name, data in files.items():
    with open(os.path.join(job_dir, name), "wb") as f:
        f.write(base64.b64decode(data))
print(marker + json.dumps({"ok": True}))
"""

_LAUNCH = """
import os, subprocess
env = dict(os.environ)
env.update(job_env)
secret_file = os.path.join(job_dir, "secrets.json")
if os.path.exists(secret_file):
    with open(secret_file) as f:
        env.update(json.load(f))
    os.remove(secret_file)
with open(os.path.join(job_dir, "job.log"), "ab") as log:
    proc = subprocess.Popen(
        ["sh", os.path.join(job_dir, "run.sh")], cwd=job_dir, env=env, stdin=subprocess.DEVNULL,
        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )
with open(os.path.join(job_dir, "pid"), "w") as f:
    f.write(str(proc.pid))
print(marker + json.dumps({"pid": proc.pid}))
"""

_STATUS = """
import os
result = {"exit": None, "alive": False}
exit_file = os.path.join(job_dir, "exit_code")
if os.path.exists(exit_file):
    with open(exit_file) as f:
        result["exit"] = f.read().strip()
try:
    with open(os.path.join(job_dir, "pid")) as f:
        os.kill(int(f.read()), 0)
    result["alive"] = True
except Exception:
    pass
print(marker + json.dumps(result))
"""

_TAIL = """
import os
text = ""
try:
    with open(os.path.join(job_dir, "job.log"), "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - limit))
        text = f.read().decode("utf-8", "replace")
except OSError:
    pass
print(marker + json.dumps({"log": text}))
"""

_KILL = """
import os, signal, time
try:
    with open(os.path.join(job_dir, "pid")) as f:
        pid = int(f.read())
    os.killpg(pid, signal.SIGTERM)
    time.sleep(5)
    os.killpg(pid, signal.SIGKILL)
except Exception:
    pass
print(marker + json.dumps({"ok": True}))
"""


def _parse(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        if line.startswith(MARKER):
            return json.loads(line[len(MARKER) :])
    raise InfrastructureError(f"Unexpected Colab output: {stdout.strip()[-500:]!r}")


def parse_usage(text: str) -> dict[str, float]:
    """``colab usage`` output -> {"balance", "rate", "assignments"}."""
    values: dict[str, float] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        word = rest.strip().split(" ")[0].split("/")[0] if rest.strip() else ""
        try:
            number = float(word)
        except ValueError:
            continue
        if key.strip() == "Current balance":
            values["balance"] = number
        elif key.strip() == "Usage rate":
            values["rate"] = number
        elif key.strip() == "Active assignments":
            values["assignments"] = number
    if "balance" not in values:
        raise InfrastructureError(f"Could not read the Colab compute unit balance from: {text.strip()[:300]!r}")
    return values


class ColabCli:
    """The ``colab`` command, with session state kept in ``config_path``."""

    def __init__(self, binary: str, config_path: Path, auth: str | None = None) -> None:
        self.binary = binary
        self.config_path = config_path
        self.auth = auth

    def _run(self, args: list[str], *, input: str | None = None, timeout: float = 300) -> tuple[int, str]:
        cmd = [self.binary, "--config", str(self.config_path)]
        if self.auth:
            cmd.append(f"--auth={self.auth}")
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            done = subprocess.run(
                cmd + args, input=input, capture_output=True, text=True, timeout=timeout, stdin=None if input is not None else subprocess.DEVNULL
            )
        except subprocess.TimeoutExpired as exc:
            raise InfrastructureError(f"colab {args[0]} timed out after {timeout:.0f}s") from exc
        return done.returncode, done.stdout + done.stderr

    def usage(self) -> dict[str, float]:
        code, out = self._run(["usage"], timeout=120)
        if code != 0:
            raise InfrastructureError(f"colab usage failed: {out.strip()[-500:]}")
        return parse_usage(out)

    def new(self, name: str, gpu: str | None) -> None:
        args = ["new", "-s", name] + (["--gpu", gpu] if gpu else [])
        code, out = self._run(args, timeout=1200)  # allocation retries with backoff
        if code == 0:
            return
        if "rejected accelerator" in out:
            raise NotEntitledError(f"Colab will not allocate {gpu} for this account: {out.strip()[-300:]}")
        raise InfrastructureError(f"colab new failed: {out.strip()[-500:]}")

    def execute(self, name: str, code: str, timeout: float = 180) -> dict[str, Any]:
        status, out = self._run(["exec", "-s", name, "--timeout", "60"], input=code, timeout=timeout)
        if "appears to be lost" in out or "not found" in out.lower():
            raise SessionLostError(f"Colab runtime {name} is gone: {out.strip()[-300:]}")
        if status != 0 and MARKER not in out:
            raise InfrastructureError(f"colab exec failed: {out.strip()[-500:]}")
        return _parse(out)

    def upload(self, name: str, local: Path, remote: str) -> None:
        code, out = self._run(["upload", "-s", name, str(local), remote], timeout=300)
        if code != 0 or "failed" in out.lower():
            raise InfrastructureError(f"colab upload failed: {out.strip()[-500:]}")

    def stop(self, name: str) -> None:
        code, out = self._run(["stop", "-s", name], timeout=300)
        if code != 0 and "not found" not in out.lower():
            raise InfrastructureError(f"colab stop failed: {out.strip()[-500:]}")


class ColabProvider(Provider):
    name = "colab"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        binary: str = "colab",
        auth: str | None = None,
        runtimes: tuple[str, ...] | list[str] = tuple(RUNTIMES),
        units_per_hour: dict[str, float] | None = None,
        usd_per_unit: float = 0.1,
        max_concurrency: int = 2,
        workdir: str = "/content/neocompute",
        storage: Storage | None = None,
        cli: Any = None,
    ) -> None:
        unknown = [r for r in runtimes if r not in RUNTIMES]
        if unknown:
            raise ConfigError(f"Unknown Colab runtimes {unknown}; known: {', '.join(RUNTIMES)}")
        self.rates = {k: float(v) for k, v in (units_per_hour or {}).items()}
        if any(v <= 0 for v in self.rates.values()) or usd_per_unit <= 0:
            raise ConfigError("colab: units_per_hour and usd_per_unit must be positive; runtimes are never free")
        self.root = Path(root).expanduser().absolute()
        self.runtimes = tuple(runtimes)
        self.usd_per_unit = float(usd_per_unit)
        self.max_concurrency = max_concurrency
        self.workdir = workdir.rstrip("/")
        self._storage = storage
        self.cli = cli or ColabCli(binary, self.root / "cli" / "sessions.json", auth)
        self._balance: tuple[float, float] | None = None  # (monotonic time read, units)
        self._balance_error: str | None = None
        self._balance_at: float | None = None  # wall time of the last reading

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> ColabProvider:
        root = options.pop("root", config.state_dir / "colab")
        storage = open_storage(config.storage, **config.storage_options) if config.storage else None
        return cls(root, storage=storage, **options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if options.get("cli") is None and not shutil.which(options.get("binary", "colab")):
            return "Colab CLI not found (uv tool install google-colab-cli)"
        return None

    def storage(self) -> Storage:
        storage = self._storage
        reason = None if storage is None else storage.reachable_from(self.name)
        if storage is None or not storage.remote_accessible or reason is not None:
            raise ConfigError(
                "The colab provider moves job files through storage: set Config.storage to an "
                "s3:// or hf://buckets/... URL" + (f" ({reason})" if reason else "")
            )
        return storage

    # Discovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=True,
            custom_images=True,
            code_mounts=True,
            volumes=True,
            secrets=True,
            cancellation=True,
            logs=True,
            quota_discovery=True,
            max_timeout=MAX_TIMEOUT,
            max_concurrency=self.max_concurrency,
            notes=(
                "Runs only on compute units: a job starts only if the balance covers its full timeout.",
                "Unit rates are estimates until a job has run; the observed rate replaces a lower one.",
            ),
        )

    def _rates_file(self) -> Path:
        return self.root / "observed_rates.json"

    def _denied_file(self) -> Path:
        return self.root / "not_entitled.json"

    def _read_json(self, path: Path) -> dict[str, Any]:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)

    def units_per_hour(self, runtime: str) -> float:
        configured = self.rates.get(runtime, RUNTIMES[runtime].units_per_hour)
        observed = self._read_json(self._rates_file()).get(runtime, 0.0)
        return max(configured, float(observed))

    async def balance(self, *, fresh: bool = False) -> float | None:
        """Compute units left, as Colab reports them (cached briefly); ``None`` if unreadable."""
        if fresh or self._balance is None or time.monotonic() - self._balance[0] > _BALANCE_TTL:
            try:
                usage = await asyncio.to_thread(self.cli.usage)
            except Exception as exc:
                self._balance, self._balance_error = None, str(exc)
                return None
            self._balance, self._balance_error = (time.monotonic(), usage["balance"]), None
            self._balance_at = time.time()
        return self._balance[1]

    async def offers(self) -> list[ComputeOffer]:
        self.storage()
        units = await self.balance()
        denied = self._read_json(self._denied_file())
        offers = []
        for name in self.runtimes:
            runtime = RUNTIMES[name]
            reason = None
            if units is None:
                reason = f"could not read the compute unit balance ({self._balance_error})"
            elif units <= 0:
                reason = "no compute units: Colab's terms do not allow workers on free runtimes"
            elif time.time() - float(denied.get(name, 0)) < _DENIED_TTL:
                reason = f"this Colab account cannot allocate {name.upper()} (plan or quota); retried after a day"
            offers.append(
                ComputeOffer(
                    provider=self.name,
                    name=name,
                    gpu=GPUOffer(type=runtime.gpu, count=1, vram_gb=runtime.vram_gb) if runtime.gpu else None,
                    cpu=runtime.cpu,
                    memory_gb=runtime.memory_gb,
                    price_per_hour=round(self.units_per_hour(name) * self.usd_per_unit, 6),
                    quota=QUOTA_NAME,
                    max_timeout=MAX_TIMEOUT,
                    available=reason is None,
                    unavailable_reason=reason,
                )
            )
        return offers

    def quota_policies(self) -> list[QuotaPolicy]:
        units = self._balance[1] if self._balance is not None else 0.0
        starts = None if self._balance_at is None else datetime.fromtimestamp(self._balance_at, timezone.utc)
        return [
            QuotaPolicy(
                name=QUOTA_NAME,
                unit="usd",
                limit=max(0.0, units) * self.usd_per_unit,
                period="none",
                starts_at=starts,
                hard=True,
            )
        ]

    # Job lifecycle

    def _state_file(self, job_id: str) -> Path:
        return self.root / "jobs" / f"{job_id}.json"

    def _read_state(self, job_id: str) -> dict[str, Any]:
        return self._read_json(self._state_file(job_id))

    def _write_state(self, job_id: str, **fields: Any) -> dict[str, Any]:
        state = {**self._read_state(job_id), **fields}
        self._write_json(self._state_file(job_id), state)
        return state

    def _job_dir(self, job_id: str) -> str:
        return f"{self.workdir}/{job_id}"

    def _committed_units(self, exclude: str) -> float:
        """Units still reserved by this provider's other running jobs (their full timeout)."""
        total = 0.0
        for path in (self.root / "jobs").glob("*.json"):
            state = self._read_json(path)
            if path.stem == exclude or "result" in state or "rate" not in state:
                continue
            total += state["rate"] * state["timeout"] / 3600
        return total

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        storage = self.storage()
        timeout = workload.resources.timeout
        rate = self.units_per_hour(offer.name)
        need = rate * timeout / 3600
        units = await self.balance(fresh=True)
        committed = self._committed_units(job_id)
        if units is None or units - committed < need:
            raise InfrastructureError(
                f"Colab compute units ({units if units is not None else 'unknown'} left, {committed:.2f} held by "
                f"running jobs) do not cover this job: up to {need:.2f} units for {timeout}s on {offer.name}",
                job_id=job_id,
            )
        prefix = f"jobs/{job_id}"
        files = await asyncio.to_thread(bundle.job_files, workload)
        await asyncio.to_thread(storage._prepare)
        await asyncio.gather(*(storage.put(f"{prefix}/{name}", data) for name, data in files.items()))
        artifact = await ArtifactStore(storage).put(bundle.runtime_archive(), suffix=".zip")
        requirements = bundle.requirements(workload, storage.remote_requirements())
        script = bootstrap.render(
            python_version=workload.image.python_version,
            requirements=requirements,
            runtime_url=artifact.url,
            runtime_sha256=artifact.sha256,
            job_url=storage.url_for(prefix),
            storage_options=storage.remote_options(),
        )
        session = "nc-" + job_id.removeprefix("job-")
        job_dir = self._job_dir(job_id)
        self._write_state(job_id, session=session, rate=rate, timeout=timeout, created_at=time.time())
        try:
            try:
                await asyncio.to_thread(self.cli.new, session, RUNTIMES[offer.name].gpu_flag)
            except NotEntitledError:
                denied = self._read_json(self._denied_file())
                self._write_json(self._denied_file(), {**denied, offer.name: time.time()})
                raise
            sources = {"bootstrap.py": script, "run.sh": run_script(timeout, workload.image.python_version, requirements)}
            files_b64 = {k: base64.b64encode(v.encode()).decode() for k, v in sources.items()}
            await asyncio.to_thread(
                self.cli.execute, session, _cell(_PREPARE, job_dir=job_dir, files=files_b64, marker=MARKER)
            )
            await self._upload_secrets(session, job_id, {**storage.remote_secrets(), **workload.secrets})
            env = {"PYTHONUNBUFFERED": "1", **workload.env}
            await asyncio.to_thread(
                self.cli.execute, session, _cell(_LAUNCH, job_dir=job_dir, job_env=env, marker=MARKER)
            )
        except Exception as exc:
            self._write_state(job_id, result=JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message=str(exc)).model_dump(mode="json"))
            await self._stop(session)
            await storage.delete_prefix(prefix)
            if isinstance(exc, InfrastructureError):
                raise InfrastructureError(str(exc), job_id=job_id) from exc
            raise InfrastructureError(f"Could not start the job on Colab: {exc}", job_id=job_id) from exc
        self._write_state(job_id, started_at=time.time())
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=session,
            function=workload.name,
            data={"prefix": prefix, "runtime": offer.name, "timeout": timeout},
        )

    async def _upload_secrets(self, session: str, job_id: str, secrets: dict[str, str]) -> None:
        if not secrets:
            return
        local = self.root / "secrets" / f"{job_id}.json"
        local.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(local, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(secrets, f)
            await asyncio.to_thread(self.cli.upload, session, local, f"{self._job_dir(job_id)}/secrets.json")
        finally:
            local.unlink(missing_ok=True)

    async def _stop(self, session: str) -> None:
        try:
            await asyncio.to_thread(self.cli.stop, session)
        except SessionLostError:
            pass

    async def status(self, handle: JobHandle) -> JobStatus:
        state = self._read_state(handle.job_id)
        if "result" in state:
            return JobStatus.model_validate(state["result"])
        job_dir = self._job_dir(handle.job_id)
        try:
            info = await asyncio.to_thread(
                self.cli.execute, handle.provider_job_id, _cell(_STATUS, job_dir=job_dir, marker=MARKER)
            )
        except SessionLostError as exc:
            return await self._finish(handle, state, None, str(exc), lost=True)
        except InfrastructureError as exc:
            started = state.get("started_at", time.time())
            if time.time() - started > state.get("timeout", 0) + 900:
                return await self._finish(handle, state, None, f"runtime unreachable: {exc}")
            return JobStatus(state=JobState.RUNNING, message=f"could not reach the runtime: {exc}")
        if not state.get("rate_checked"):
            await self._observe_rate(handle, state)
        exit_text = info.get("exit")
        if exit_text is not None and exit_text.lstrip("-").isdigit():
            return await self._finish(handle, state, int(exit_text), None)
        if not info.get("alive"):
            return await self._finish(handle, state, None, "the job process died without an exit code")
        return JobStatus(state=JobState.RUNNING)

    async def _observe_rate(self, handle: JobHandle, state: dict[str, Any]) -> None:
        """Record the runtime's real unit rate when this is the account's only runtime."""
        self._write_state(handle.job_id, rate_checked=True)
        try:
            usage = await asyncio.to_thread(self.cli.usage)
        except Exception:
            return
        if usage.get("assignments") != 1 or not usage.get("rate"):
            return
        runtime = handle.data["runtime"]
        observed = self._read_json(self._rates_file())
        if usage["rate"] > float(observed.get(runtime, 0.0)):
            self._write_json(self._rates_file(), {**observed, runtime: usage["rate"]})

    async def _finish(
        self, handle: JobHandle, state: dict[str, Any], exit_code: int | None, problem: str | None, *, lost: bool = False
    ) -> JobStatus:
        """Record the outcome, keep the log, and stop the runtime (billing stops)."""
        runtime = time.time() - state["started_at"] if state.get("started_at") else None
        if not lost:
            await self._save_log(handle)
        if state.get("cancelled"):
            status = JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, runtime_seconds=runtime)
        elif exit_code == 0:
            status = JobStatus(state=JobState.SUCCEEDED, exit_code=0, runtime_seconds=runtime)
        elif exit_code in (124, 137):
            status = JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, exit_code=exit_code, message="timed out", runtime_seconds=runtime)
        else:
            status = JobStatus(
                state=JobState.FAILED,
                failure=FailureKind.INFRASTRUCTURE,
                exit_code=exit_code,
                message=problem or f"exit code {exit_code}",
                runtime_seconds=runtime,
            )
        await self._stop(handle.provider_job_id)
        self._write_state(handle.job_id, result=status.model_dump(mode="json"))
        return status

    def _log_file(self, job_id: str) -> Path:
        return self.root / "logs" / f"{job_id}.log"

    async def _save_log(self, handle: JobHandle) -> None:
        try:
            text = await self._tail(handle)
        except InfrastructureError:
            return
        path = self._log_file(handle.job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    async def _tail(self, handle: JobHandle) -> str:
        cell = _cell(_TAIL, job_dir=self._job_dir(handle.job_id), limit=_LOG_CHARS, marker=MARKER)
        info = await asyncio.to_thread(self.cli.execute, handle.provider_job_id, cell)
        return str(info.get("log", ""))

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        storage = self.storage()
        found: dict[str, bytes] = {}
        for name in names:
            try:
                found[name] = await storage.get(f"{handle.data['prefix']}/{name}")
            except FileNotFoundError:
                pass
        return found

    async def logs(self, handle: JobHandle) -> str:
        saved = self._log_file(handle.job_id)
        if saved.exists():
            return saved.read_text(encoding="utf-8")
        if "result" in self._read_state(handle.job_id):
            return ""
        try:
            return await self._tail(handle)
        except InfrastructureError:
            return ""

    async def cancel(self, handle: JobHandle) -> None:
        state = self._read_state(handle.job_id)
        if "result" in state:
            return
        state = self._write_state(handle.job_id, cancelled=True)
        try:
            await asyncio.to_thread(
                self.cli.execute, handle.provider_job_id, _cell(_KILL, job_dir=self._job_dir(handle.job_id), marker=MARKER)
            )
        except InfrastructureError:
            pass  # stopping the runtime ends the job anyway
        await self._finish(handle, state, None, "cancelled")

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        await self._stop(handle.provider_job_id)
        await self.storage().delete_prefix(handle.data["prefix"])
        self._state_file(handle.job_id).unlink(missing_ok=True)
        self._log_file(handle.job_id).unlink(missing_ok=True)

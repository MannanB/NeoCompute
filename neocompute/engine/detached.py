"""Detached runs: your script keeps going after this machine goes away.

Jobs on a provider never needed this machine. What needs it is everything
around them: the script that submits them and uses their results, and the
moving of a call whose machine was lost. ``launch`` runs that part as a job
too, on a small CPU machine: one you own (``ssh``), or a few cents a day at a
provider. No server to run: the run is a job like any other, with a call id for
``ncpt status``, ``logs`` and ``cancel``.

The run's own jobs show up in this machine's history through the home
(``sync``), marked with the run that owns them (``JobRecord.driver``). While
the run is alive only it acts on them. Once it has ended, however it ended,
this machine takes over: their records become ordinary ones, with
what the providers need to finish or delete their machines.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import zipfile
from dataclasses import asdict, dataclass
from importlib import metadata
from pathlib import Path, PurePosixPath

from neocompute import credentials
from neocompute.config import Config, get_config
from neocompute.core.bundle import tree_size
from neocompute.core.resources import ResourceSpec
from neocompute.core.state import JobRecord, get_store
from neocompute.core.workload import DEFAULT_IGNORE, ImageSpec, Mount, python_function_workload
from neocompute.engine import driver, jobcontext
from neocompute.engine.refresh import refresh_job
from neocompute.engine.scheduler import Scheduler
from neocompute.errors import ComputeError, ConfigError, JobNotFoundError, NoEligibleOfferError
from neocompute.providers import AUTO, auto_provider_names, get_provider, provider_availability
from neocompute.runtime import seal

log = logging.getLogger("neocompute")

HOSTS = ("ssh", "modal", "huggingface", "gcp", "lightning")
"""Where a detached script may run when you don't say: machines of yours, or a provider's own datacenters.
It holds your provider logins, so never a marketplace machine by default."""
DEFAULT_TIMEOUT = 24 * 3600
MAX_PROJECT_BYTES = 50_000_000
IGNORE = (*DEFAULT_IGNORE, ".env", ".env.*", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".ipynb_checkpoints", "venv")
_STATE_FILES = ("kaggle/neocompute-key.json",)
"""Provider state a run should share instead of making its own."""


@dataclass
class Run:
    """What this machine remembers about a detached run."""

    call_id: str
    script: str
    key: str
    job_id: str | None = None
    done: bool = False
    """It has ended and its jobs were taken over."""


def _runs_dir(config: Config) -> Path:
    return config.state_dir / "runs"


def _save(run: Run, config: Config) -> None:
    path = _runs_dir(config) / f"{run.call_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(asdict(run)), encoding="utf-8")
    tmp.replace(path)


def get_run(call_id: str, config: Config | None = None) -> Run | None:
    path = _runs_dir(config or get_config()) / f"{call_id}.json"
    return Run(**json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None


def _open_runs(config: Config) -> list[Run]:
    runs = [Run(**json.loads(p.read_text(encoding="utf-8"))) for p in sorted(_runs_dir(config).glob("call-*.json"))]
    return [r for r in runs if not r.done and r.job_id]


# Starting one


def script_requirements(source: str) -> list[str]:
    """``dependencies`` of the script's inline metadata (PEP 723: ``# /// script``), as ``uv run`` reads them."""
    match = re.search(r"(?m)^# /// script\s*$\n(?P<body>(?:^#(?: .*)?$\n)+?)^# ///\s*$", source)
    if not match:
        return []
    import tomllib

    text = "".join(line[2:] if line.startswith("# ") else line[1:] for line in match["body"].splitlines(keepends=True))
    return [str(d) for d in tomllib.loads(text).get("dependencies", [])]


_OWN = ("cloudpickle", "pydantic", "fsspec", "certifi")
_SDKS = {"modal": "modal", "huggingface": "huggingface_hub", "kaggle": "kaggle", "lightning": "lightning-sdk"}
"""The package each provider needs, for those that can be used from elsewhere. Kept in step with pyproject.toml by a test."""


def own_requirements(providers: list[str]) -> list[str]:
    """What neocompute itself needs there, at the versions installed here."""
    pinned = []
    for name in (*_OWN, *(_SDKS[p] for p in providers if p in _SDKS)):
        try:
            pinned.append(f"{name}=={metadata.version(name)}")
        except metadata.PackageNotFoundError:
            pinned.append(name)
    return pinned


@dataclass(frozen=True)
class Launched:
    call_id: str
    job_id: str
    provider: str
    offer: str
    price_per_hour: float | None
    sent: list[str]
    """Providers whose logins the run was given."""
    kept: dict[str, str]
    """Providers it can't use, and why."""


async def launch(
    script: str | os.PathLike[str],
    args: list[str] | None = None,
    *,
    on: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    packages: list[str] | None = None,
    env: list[str] | None = None,
    providers: list[str] | None = None,
    cpu: float = 0.5,
    memory_gb: float = 1.0,
) -> Launched:
    """Start ``script`` on ``on`` (default: the best of ``HOSTS``) and return once it is submitted.

    The directory you are in goes with it (or the script's, if that is elsewhere), without ``.env`` files.
    ``packages`` are what the script itself imports, besides its inline metadata; ``env`` names
    variables of this shell to pass on; ``providers`` limits whose logins are sent.
    """
    config = get_config()
    path = Path(script).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"No such script: {script}")
    root = Path.cwd().resolve()
    if not path.is_relative_to(root):
        root = path.parent
    size = tree_size(root, IGNORE, stop=MAX_PROJECT_BYTES)
    if size > MAX_PROJECT_BYTES:
        raise ConfigError(
            f"{root} is over {MAX_PROJECT_BYTES // 1_000_000} MB, and all of it would be sent with the script. "
            "Run this from a directory with just the code, and keep data in a volume."
        )
    missing = [name for name in env or [] if name not in os.environ]
    if missing:
        raise ConfigError(f"Not set in this shell: {', '.join(missing)}")
    if on in ("local", AUTO):
        raise ConfigError("A detached run needs a machine other than this one: name a provider, or leave it out")

    sent: dict[str, credentials.Portable] = {}
    kept: dict[str, str] = {}
    for name in providers or [p for p in auto_provider_names(config) if p != "local"]:
        reason = provider_availability(name, config)
        if reason is not None:
            if providers:
                raise ConfigError(f"{name}: {reason}")
            continue
        login = credentials.portable(name)
        if isinstance(login, str):
            kept[name] = login
        else:
            sent[name] = login

    call_id = jobcontext.new_call_id()
    run = Run(call_id, path.name, base64.b64encode(seal.new_key()).decode())
    options = {n: {k: v for k, v in o.items() if k != "root"} for n, o in config.providers.items()}
    spec = {
        "call_id": call_id,
        "key": run.key,
        "config": {
            **config.model_dump(mode="json", exclude={"state_dir"}),
            "provider": AUTO if config.provider == "local" else config.provider,  # "local" there is a tiny machine
            "auto_providers": list(sent),
            "providers": options,
        },
        "env": {**{k: v for p in sent.values() for k, v in p.env.items()}, **{n: os.environ[n] for n in env or []}},
        "files": {k: v for p in sent.values() for k, v in p.files.items()},
        "state_files": {
            n: (config.state_dir / n).read_text(encoding="utf-8") for n in _STATE_FILES if (config.state_dir / n).is_file()
        },
    }
    requirements = [
        *own_requirements(list(sent)),
        *script_requirements(path.read_text(encoding="utf-8")),
        *(packages or []),
    ]
    workload = python_function_workload(
        name=f"run {path.name}",
        fn=driver.main,
        args=(path.relative_to(root).as_posix(), list(args or [])),
        kwargs={},
        resources=ResourceSpec(cpu=cpu, memory_gb=memory_gb, timeout=timeout, spot=False),
        image=ImageSpec(
            pip_packages=tuple(dict.fromkeys(requirements)),
            mounts=(Mount(source=str(root), target=driver.PROJECT_DIR, is_dir=True, ignore=IGNORE),),
        ),
        secrets={driver.ENV_SPEC: json.dumps(spec)},
    )
    _save(run, config)  # before submitting: without the key, the run's state can't be read
    scheduler = Scheduler(config.model_copy(update={"auto_providers": list(HOSTS)}))
    try:
        provider, handle = await scheduler.submit(workload, provider=on or AUTO, call_id=call_id)
    except BaseException as exc:
        (_runs_dir(config) / f"{call_id}.json").unlink(missing_ok=True)
        if isinstance(exc, NoEligibleOfferError):
            exc.add_note("A detached run needs a small CPU machine: log in to Modal or Hugging Face, or add a machine of yours (`ncpt login ssh`).")
        raise
    run.job_id = handle.job_id
    _save(run, config)
    record = scheduler.store.get_job(handle.job_id)
    return Launched(call_id, handle.job_id, provider.name, record.offer.name if record.offer else "", record.price, list(sent), kept)


# Following one


def _take_files(archive: zipfile.ZipFile, config: Config) -> None:
    for name in archive.namelist():
        parts = PurePosixPath(name).parts
        if parts[0] != "files" or ".." in parts or len(parts) < 3:
            continue
        root = config.providers.get(parts[1], {}).get("root")
        dest = Path(root or config.state_dir / parts[1]).expanduser().joinpath(*parts[2:])
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.touch(mode=0o600)
            dest.write_bytes(archive.read(name))


async def sync_run(run: Run, config: Config, ended: bool = False) -> None:
    """Bring the history up to date with ``run``, and take its jobs over once it has ended."""
    store = get_store(config.state_dir)
    try:
        ended = ended or (await refresh_job(store.get_job(str(run.job_id)), config)).state.is_terminal
    except JobNotFoundError:  # forgotten here
        ended = True
    home = jobcontext.home_storage(config)
    try:
        sealed = await home.get(driver.state_key(run.call_id))
    except FileNotFoundError:
        sealed = None  # nothing submitted yet
    if sealed is not None:
        with zipfile.ZipFile(io.BytesIO(seal.unseal(base64.b64decode(run.key), sealed))) as archive:
            store.import_jobs(json.loads(archive.read("jobs.json")), driver=run.call_id)
            if ended:
                _take_files(archive, config)
    if ended:
        store.release_jobs(run.call_id)
        run.done = True
        _save(run, config)
        await home.delete_prefix(f"runs/{run.call_id}")


async def sync(config: Config | None = None) -> None:
    """``sync_run`` for every run that has not ended. Never raises: the home may be out of reach."""
    config = config or get_config()

    async def one(run: Run) -> None:
        try:
            await sync_run(run, config)
        except Exception as exc:
            log.warning("Could not read the state of the detached run %s: %s", run.call_id, exc)

    await asyncio.gather(*(one(run) for run in _open_runs(config)))


async def cancel(run: Run, config: Config) -> None:
    """Stop a run, then every job it had running."""
    store = get_store(config.state_dir)
    record = store.get_job(str(run.job_id))
    if not record.state.is_terminal and record.handle is not None:
        await get_provider(record.provider, config).cancel(record.handle)
        await asyncio.sleep(CANCEL_SETTLE)  # for its last state to reach the home
    await sync_run(run, config, ended=True)
    for child in store.jobs_started_by(run.call_id):
        if child.state.is_terminal or child.handle is None:
            continue
        try:
            provider = get_provider(child.provider, config)
            await provider.cancel(child.handle)
            store.update_status(child.job_id, await provider.status(child.handle))
        except Exception as exc:
            log.warning("Could not cancel %s on %s: %s", child.job_id, child.provider, exc)


CANCEL_SETTLE = 5.0


def check_not_owned(record: JobRecord) -> None:
    """Raise if a running detached run is in charge of this job."""
    if record.driver is not None:
        raise ComputeError(f"{record.job_id} belongs to the detached run {record.driver}; cancel that instead: ncpt cancel {record.driver}")

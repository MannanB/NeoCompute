"""Local provider: runs workloads on this machine as subprocesses or in Docker.

Options (``configure(providers={"local": {...}})``):

* ``mode``: ``"subprocess"`` (default) or ``"docker"``.
* ``python``: interpreter for subprocess mode (default: the current one).
* ``max_concurrency``: parallel jobs for ``Function.map`` (default: CPU count).
* ``docker_image``: image for docker mode (default: ``python:<version>-slim``).
* ``root``: data directory (default: ``<state_dir>/local``).

Subprocess mode uses the host environment. It cannot install packages, so
it checks that the image's packages are already installed. Mounts and
volumes go inside the job directory; use ``neocompute.resolve_path`` to
reach them. Volumes are snapshots synced by the worker, as on every other
provider (see ``neocompute.runtime.context``).

Each job lives in ``<root>/jobs/<job_id>/``, and a separate launcher
process supervises it. Status comes from files in that directory and the
launcher's pid, so a new client process can reattach to its jobs.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import warnings
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import cloudpickle

from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload, host_python_version
from neocompute.errors import ConfigError, InfrastructureError, UnsupportedCapabilityError
from neocompute.providers.base import Provider, ProviderStore
from neocompute.runtime.paths import ENV_PATH_MAP
from neocompute.runtime.worker import ENV_JOB_DIR, MANIFEST_FILE

if TYPE_CHECKING:
    from neocompute.config import Config
    from neocompute.storage import Storage

_LAUNCHER = Path(__file__).with_name("_local_launcher.py")
_PACKAGE_DIR = Path(__file__).resolve().parent.parent

EXIT_FILE = ".exit.json"
CANCEL_FILE = ".cancelled"
PID_FILE = ".pid"
LOG_FILE = "logs.txt"
FS_DIR = "fs"

CONTAINER_JOB_DIR = "/neocompute/job"
CONTAINER_LIB_DIR = "/neocompute/lib"

Mode = Literal["subprocess", "docker"]


def _detect_gpus() -> list[tuple[str, float | None]]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run(
            [exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    gpus: list[tuple[str, float | None]] = []
    for line in out.strip().splitlines():
        name, _, mem = line.rpartition(",")
        try:
            vram: float | None = round(float(mem) / 1024, 1)
        except ValueError:
            vram = None
        gpus.append((name.strip(), vram))
    return gpus


def _total_memory_gb() -> float | None:
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3, 1)
    except (ValueError, OSError, AttributeError):
        return None


def _is_installed(requirement: str) -> bool:
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    if not match:
        return False
    try:
        metadata.distribution(match.group(1))
    except metadata.PackageNotFoundError:
        return False
    return True


def _python_path() -> list[str]:
    seen: list[str] = []
    for entry in sys.path:
        entry = entry or os.getcwd()
        if entry not in seen and os.path.isdir(entry):
            seen.append(entry)
    return seen


_WINDOWS = os.name == "nt"


def _pid_alive(pid: int) -> bool:
    if _WINDOWS:  # os.kill(pid, 0) would send CTRL_C_EVENT on Windows
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_group(pid: int, force: bool) -> None:
    """Stop a launcher and everything it started: its session on POSIX, its process tree on Windows."""
    if _WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", *(["/F"] if force else [])], capture_output=True)
        return
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


# Windows: a process group of its own (no Ctrl-C from your terminal) and a hidden console,
# so jobs outlive the terminal and never open a window. POSIX: a new session.
_DETACH: dict[str, Any] = (
    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    if _WINDOWS
    else {"start_new_session": True}
)


class LocalProvider(Provider):
    local_filesystem = True
    name = "local"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        mode: Mode = "subprocess",
        python: str | None = None,
        max_concurrency: int | None = None,
        docker_image: str | None = None,
        docker_binary: str = "docker",
        storage_dir: str | os.PathLike[str] | None = None,
        store_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        if mode not in ("subprocess", "docker"):
            raise ConfigError(f"Local provider mode must be 'subprocess' or 'docker', not {mode!r}")
        self.root = Path(root).expanduser().absolute()
        self.jobs_dir = self.root / "jobs"
        self.storage_dir = Path(storage_dir).absolute() if storage_dir else None
        self.store_dir = Path(store_dir).absolute() if store_dir else self.root / "store"
        self.mode: Mode = mode
        self.python = python or sys.executable
        self.max_concurrency = max_concurrency or os.cpu_count() or 1
        self.docker_image = docker_image
        self.docker_binary = docker_binary
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._offers: list[ComputeOffer] | None = None

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if options.get("mode") == "docker" and not shutil.which(options.get("docker_binary", "docker")):
            return "docker not found"
        return None

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> LocalProvider:
        from neocompute.core.volumes import local_store_dir

        root = options.pop("root", config.state_dir / "local")
        options.setdefault("store_dir", local_store_dir(config))
        if config.home is None:
            options.setdefault("storage_dir", config.state_dir / "storage")
        elif "://" not in config.home or config.home.startswith("file://"):
            from neocompute.storage import local_path

            options.setdefault("storage_dir", local_path(config.home))
        return cls(root, **options)

    # Discovery

    def _gpus(self) -> list[tuple[str, float | None]]:
        return _detect_gpus()

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=bool(self._gpus()),
            custom_images=self.mode == "docker",
            system_packages=self.mode == "docker",
            registry_images=self.mode == "docker",
            max_concurrency=self.max_concurrency,
            notes=(
                ("Subprocess mode uses the host Python environment; mounts are reached via resolve_path.",)
                if self.mode == "subprocess"
                else ("Docker mode installs packages on every run; no image caching yet.",)
            ),
        )

    def volume_storage(self) -> Storage:
        """A directory on this machine (only local jobs reach it)."""
        from neocompute.storage.local import LocalStorage

        return LocalStorage(str(self.root / "volumes"))

    async def store(self) -> ProviderStore:
        return ProviderStore(url=str(self.store_dir), local=True, client_url=str(self.store_dir))

    async def offers(self) -> list[ComputeOffer]:
        if self._offers is None:
            gpus = await asyncio.to_thread(self._gpus)
            gpu = None
            if gpus:
                vrams = [v for _, v in gpus if v is not None]
                gpu = GPUOffer(type=gpus[0][0], count=len(gpus), vram_gb=min(vrams) if vrams else None)
            self._offers = [
                ComputeOffer(
                    provider=self.name,
                    name=f"local-{self.mode}",
                    gpu=gpu,
                    cpu=float(os.cpu_count() or 1),
                    memory_gb=_total_memory_gb(),
                    price_per_hour=0.0,
                )
            ]
        return self._offers

    def validate(self, workload: Workload) -> None:
        if self.mode == "subprocess":
            missing = [p for p in workload.image.pip_packages if not _is_installed(p)]
            if missing:
                raise UnsupportedCapabilityError(
                    "Local subprocess mode uses the host environment, and these packages are not installed: "
                    f"{', '.join(missing)}. Install them, or use providers={{'local': {{'mode': 'docker'}}}}."
                )
            wanted = ".".join(workload.image.python_version.split(".")[:2])
            if wanted != host_python_version():
                warnings.warn(
                    f"Image asks for Python {wanted} but local subprocess mode runs Python {host_python_version()}",
                    stacklevel=2,
                )
            workload = workload.model_copy(
                update={"image": workload.image.model_copy(update={"pip_packages": ()})}
            )
        super().validate(workload)

    # Job lifecycle

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer | None = None) -> JobHandle:
        return await asyncio.to_thread(self._submit, workload, job_id)

    def _handle(self, job_id: str, job_dir: Path, pid: int, function: str | None) -> JobHandle:
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=str(pid),
            function=function,
            data={"job_dir": str(job_dir), "pid": pid, "mode": self.mode},
        )

    def _submit(self, workload: Workload, job_id: str) -> JobHandle:
        job_dir = self.jobs_dir / job_id
        pid_file = job_dir / PID_FILE
        if pid_file.exists():  # already submitted: do not start it twice
            return self._handle(job_id, job_dir, int(pid_file.read_text(encoding="utf-8")), workload.name)
        job_dir.mkdir(parents=True, exist_ok=True)

        try:
            for rel, data in workload.inputs.items():
                dest = (job_dir / rel).resolve()
                if not dest.is_relative_to(job_dir.resolve()):
                    raise ValueError(f"Input path escapes job directory: {rel!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            if workload.image.workdir and MANIFEST_FILE not in workload.inputs:  # mounts are placed here; the worker only moves in
                (job_dir / MANIFEST_FILE).write_text(json.dumps({"workdir": workload.image.workdir}), encoding="utf-8")
            path_map = self._materialize(job_dir, workload)
        except OSError as exc:
            raise InfrastructureError(f"Could not prepare job directory: {exc}", job_id=job_id) from exc

        if self.mode == "subprocess":
            cmd, env, on_timeout = self._subprocess_command(workload, job_dir, path_map)
        else:
            cmd, env, on_timeout = self._docker_command(workload, job_dir, job_id)

        launcher = [sys.executable, str(_LAUNCHER), "--exit-file", str(job_dir / EXIT_FILE)]
        launcher += ["--timeout", str(workload.resources.timeout)]
        if on_timeout:
            launcher += ["--on-timeout", json.dumps(on_timeout)]
        launcher += ["--", *cmd]

        try:
            with open(job_dir / LOG_FILE, "ab") as log:
                proc = subprocess.Popen(
                    launcher,
                    cwd=job_dir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    **_DETACH,
                )
        except OSError as exc:
            raise InfrastructureError(f"Could not start job: {exc}", job_id=job_id) from exc
        # Reap the launcher as soon as it exits, even if nobody polls this job.
        threading.Thread(target=proc.wait, name=f"reap-{job_id}", daemon=True).start()
        self._procs[job_id] = proc
        pid_file.write_text(str(proc.pid), encoding="utf-8")
        return self._handle(job_id, job_dir, proc.pid, workload.name)

    def _materialize(self, job_dir: Path, workload: Workload) -> dict[str, str]:
        """Copy code mounts into the job directory; return remote path -> local path."""
        path_map: dict[str, str] = {}
        for mount in workload.image.mounts:
            dest = job_dir / FS_DIR / mount.target.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if mount.is_dir:
                shutil.copytree(mount.source, dest, ignore=shutil.ignore_patterns(*mount.ignore), dirs_exist_ok=True)
            else:
                shutil.copy2(mount.source, dest)
            path_map[mount.target] = str(dest)
        return path_map

    def _subprocess_command(
        self, workload: Workload, job_dir: Path, path_map: dict[str, str]
    ) -> tuple[list[str], dict[str, str], list[str] | None]:
        cmd = list(workload.command)
        if cmd and cmd[0] == "python":
            cmd[0] = self.python
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(_python_path())
        env.update(workload.env)
        env.update(workload.secrets)
        env["PYTHONUNBUFFERED"] = "1"
        env[ENV_JOB_DIR] = str(job_dir)
        env[ENV_PATH_MAP] = json.dumps(path_map)
        from neocompute.config import ENV_CLIENT_CONFIG, get_config

        env[ENV_CLIENT_CONFIG] = get_config().model_dump_json()  # so the job can call other functions as its caller would
        return cmd, env, None

    def _container_name(self, job_id: str) -> str:
        return f"neocompute-{job_id}"

    def _docker_command(
        self, workload: Workload, job_dir: Path, job_id: str
    ) -> tuple[list[str], dict[str, str], list[str] | None]:
        name = self._container_name(job_id)
        image = workload.image.base_image or self.docker_image or f"python:{workload.image.python_version}-slim"
        res = workload.resources
        cmd = [
            self.docker_binary, "run", "--rm", "--init", "--name", name,
            "-v", f"{job_dir}:{CONTAINER_JOB_DIR}",
            "-v", f"{_PACKAGE_DIR}:{CONTAINER_LIB_DIR}/neocompute:ro",
            "-w", CONTAINER_JOB_DIR,
            "-e", f"PYTHONPATH={CONTAINER_LIB_DIR}",
            "-e", f"{ENV_JOB_DIR}={CONTAINER_JOB_DIR}",
            "-e", "PYTHONUNBUFFERED=1",
        ]  # fmt: skip
        if res.gpu:
            cmd += ["--gpus", str(res.gpu.count)]
        if res.cpu:
            cmd += ["--cpus", f"{res.cpu:g}"]
        if res.memory_gb:
            cmd += ["--memory", f"{int(res.memory_gb * 1024)}m"]
        for mount in workload.image.mounts:
            cmd += ["-v", f"{job_dir / FS_DIR / mount.target.lstrip('/')}:{mount.target}:ro"]
        for shared in (self.storage_dir, self.store_dir):  # local storage, at the same path inside
            if shared is not None:
                shared.mkdir(parents=True, exist_ok=True)
                cmd += ["-v", f"{shared}:{shared}"]
        for key, value in workload.env.items():
            cmd += ["-e", f"{key}={value}"]
        for key in workload.secrets:  # value comes from the docker client's env, not argv
            cmd += ["-e", key]
        packages = [f"cloudpickle=={cloudpickle.__version__}", "fsspec", *workload.image.pip_packages]
        setup = ""
        if workload.image.apt_packages:
            setup += "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "
            setup += " ".join(shlex.quote(p) for p in workload.image.apt_packages) + " && "
        for command in workload.image.commands:
            setup += f"sh -c {shlex.quote(command)} && "
        script = (
            setup
            + "pip install --quiet --disable-pip-version-check --root-user-action=ignore "
            + " ".join(shlex.quote(p) for p in packages)
            + " && exec "
            + shlex.join(workload.command)
        )
        cmd += [image, "sh", "-c", script]
        env = dict(os.environ)
        env.update(workload.secrets)
        return cmd, env, [self.docker_binary, "rm", "-f", name]

    def _alive(self, handle: JobHandle) -> bool:
        proc = self._procs.get(handle.job_id)
        if proc is not None:
            return proc.poll() is None
        return _pid_alive(int(handle.data["pid"]))

    def _read_status(self, handle: JobHandle) -> JobStatus | None:
        job_dir = Path(handle.data["job_dir"])
        exit_file = job_dir / EXIT_FILE
        if not exit_file.exists():
            return None
        info = json.loads(exit_file.read_text(encoding="utf-8"))
        code = int(info["exit_code"])
        if info.get("timed_out"):
            return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, exit_code=code, message="timed out")
        if code == 0:
            return JobStatus(state=JobState.SUCCEEDED, exit_code=0)
        if (job_dir / CANCEL_FILE).exists():
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, exit_code=code)
        if code < 0:
            return JobStatus(
                state=JobState.FAILED,
                failure=FailureKind.INFRASTRUCTURE,
                exit_code=code,
                message=f"killed by signal {-code}",
            )
        if _WINDOWS and code >= 0xC0000000:  # an NTSTATUS crash code (access violation, stack overflow, ...)
            return JobStatus(
                state=JobState.FAILED,
                failure=FailureKind.INFRASTRUCTURE,
                exit_code=code,
                message=f"crashed with status {code:#x}",
            )
        return JobStatus(state=JobState.FAILED, failure=FailureKind.APPLICATION, exit_code=code)

    async def status(self, handle: JobHandle) -> JobStatus:
        job_dir = Path(handle.data["job_dir"])
        if not job_dir.exists():
            return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message="job directory missing")
        status = self._read_status(handle)
        if status is not None:
            return status
        if (job_dir / CANCEL_FILE).exists() and not self._alive(handle):
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED)
        if self._alive(handle):
            return JobStatus(state=JobState.RUNNING)
        # The launcher may have exited between the two checks above.
        status = self._read_status(handle)
        if status is not None:
            return status
        return JobStatus(
            state=JobState.FAILED,
            failure=FailureKind.INFRASTRUCTURE,
            message="launcher process exited without recording a status",
        )

    async def logs(self, handle: JobHandle) -> str:
        path = Path(handle.data["job_dir"]) / LOG_FILE
        if not path.exists():
            return ""
        return path.read_bytes().decode("utf-8", errors="replace")

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        job_dir = Path(handle.data["job_dir"])
        outputs: dict[str, bytes] = {}
        for name in names:
            path = job_dir / name
            if path.is_file():
                outputs[name] = path.read_bytes()
        return outputs

    async def cancel(self, handle: JobHandle) -> None:
        if (await self.status(handle)).state.is_terminal:
            return
        job_dir = Path(handle.data["job_dir"])
        (job_dir / CANCEL_FILE).touch()
        pid = int(handle.data["pid"])
        _stop_group(pid, force=False)
        for _ in range(50):
            if not self._alive(handle):
                break
            await asyncio.sleep(0.1)
        else:
            _stop_group(pid, force=True)
        if handle.data.get("mode") == "docker":
            await asyncio.to_thread(
                subprocess.run,
                [self.docker_binary, "rm", "-f", self._container_name(handle.job_id)],
                capture_output=True,
            )

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        proc = self._procs.pop(handle.job_id, None)
        if proc is not None:
            proc.wait()
        await asyncio.to_thread(shutil.rmtree, handle.data["job_dir"], ignore_errors=True)

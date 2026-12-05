"""SSH provider: run jobs on a machine of your own that you can reach over SSH.

Give it an address and a login and it uses that machine like the local
provider uses this one: a home server, a workstation with a GPU, a lab box.
It costs nothing, so with ``auto`` it is preferred over paid providers.

Connection settings come from the provider options, else ``NEOCOMPUTE_SSH_*``
environment variables, else ``ncpt login ssh``:

* ``host`` (``NEOCOMPUTE_SSH_HOST``): an address, ``user@host``,
  ``host:port`` or an alias from ``~/.ssh/config``;
* ``user`` (``NEOCOMPUTE_SSH_USER``), ``port`` (``NEOCOMPUTE_SSH_PORT``);
* ``password`` (``NEOCOMPUTE_SSH_PASSWORD``): optional. It reaches ``ssh``
  through ``SSH_ASKPASS`` in the environment, never on a command line or
  in a file. Without it, your SSH keys and agent are used;
* ``key_file`` (``NEOCOMPUTE_SSH_KEY``): a private key to use.

The machine needs a POSIX shell (Linux or macOS) and internet access the first
time, to install ``uv``, which installs the requested Python. Set ``python``
to use an interpreter already there instead. Nothing else is needed: no cloud
storage. Each job is sent over SSH as one bootstrap script (runtime, inputs
and mounts inline) into ``<workdir>/jobs/<job_id>/``, runs under ``nohup``
(wrapped in ``timeout`` where the machine has it), and its result is read
back over SSH. Secrets go in a private file the job deletes as it starts.
Writable volumes, checkpoints and source volume builds live in
``<workdir>/store`` on the machine, so they persist across jobs.

Offers come from the machine itself (CPU count, memory and ``nvidia-smi``),
read once per ``probe_ttl`` seconds. CPU and memory requests are matched
against the whole machine, not reserved.

Options: ``host``, ``user``, ``port``, ``password``, ``key_file``,
``workdir`` ("~/.neocompute-ssh"), ``python`` (default: uv), ``max_concurrency``
(1), ``probe_ttl`` (600), ``ssh_binary`` ("ssh"), ``ssh_options`` (extra
``-o`` values), ``multiplex`` (True: reuse one connection, POSIX clients only).
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers.base import Provider, ProviderStore
from neocompute.runtime import bootstrap

if TYPE_CHECKING:
    from neocompute.config import Config

_ENV = {
    "host": "NEOCOMPUTE_SSH_HOST",
    "user": "NEOCOMPUTE_SSH_USER",
    "port": "NEOCOMPUTE_SSH_PORT",
    "password": "NEOCOMPUTE_SSH_PASSWORD",
    "key_file": "NEOCOMPUTE_SSH_KEY",
}
_PASSWORD_VAR = "NEOCOMPUTE_SSH_ASKPASS_VALUE"
_EXIT_GRACE = 120.0  # seconds past the timeout before the client stops a job itself
_PYTHON_MISMATCH = 3  # the bootstrap's exit code for a Python version mismatch


def settings(options: dict[str, Any]) -> dict[str, str]:
    """Connection settings: options, else environment, else ``ncpt login ssh``. Empty values left out."""
    from neocompute.credentials import stored_credentials

    stored = stored_credentials("ssh")
    found: dict[str, str] = {}
    for key, var in _ENV.items():
        value = options.get(key) or os.environ.get(var) or stored.get(key)
        if value not in (None, ""):
            found[key] = str(value)
    return found


@dataclass(frozen=True)
class SshTarget:
    host: str
    user: str | None = None
    port: int | None = None
    password: str | None = None
    key_file: str | None = None

    @classmethod
    def parse(cls, values: dict[str, str]) -> SshTarget:
        host, user, port = values["host"].strip(), values.get("user"), values.get("port")
        if "@" in host:
            given, _, host = host.rpartition("@")
            user = user or given
        if host.count(":") == 1:  # host:port (not an IPv6 address)
            host, _, given_port = host.partition(":")
            port = port or given_port
        try:
            port_number = int(port) if port else None
        except ValueError:
            raise ConfigError(f"SSH port must be a number, not {port!r}") from None
        return cls(host, user or None, port_number, values.get("password"), values.get("key_file"))

    @property
    def label(self) -> str:
        return f"{self.user + '@' if self.user else ''}{self.host}{f':{self.port}' if self.port else ''}"


class SshRunner(Protocol):
    def __call__(self, command: str, input: bytes | None = None, timeout: float = 60) -> tuple[int, bytes, str]:
        """Run ``command`` on the machine; returns exit code, stdout and stderr (255: ssh itself failed)."""
        ...


def _control_dir() -> Path | None:
    """A short directory for connection sockets (socket paths are limited to about 100 bytes)."""
    if os.name == "nt":
        return None
    base = Path("/tmp") if Path("/tmp").is_dir() else Path(os.environ.get("TMPDIR", "/tmp"))
    path = base / f"ncpt-ssh-{os.getuid()}"
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError:
        return None
    return path


def make_ssh_runner(
    target: SshTarget,
    askpass: Path,
    ssh_binary: str = "ssh",
    ssh_options: tuple[str, ...] = (),
    multiplex: bool = True,
) -> SshRunner:
    argv = [ssh_binary, "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=30"]
    env = dict(os.environ)
    if target.password:
        _write_askpass(askpass)
        argv += ["-o", "NumberOfPasswordPrompts=1"]
        env.update(SSH_ASKPASS=str(askpass), SSH_ASKPASS_REQUIRE="force", DISPLAY=env.get("DISPLAY", ":0"))
        env[_PASSWORD_VAR] = target.password
    else:
        argv += ["-o", "BatchMode=yes"]  # never stop to ask for anything
    control = _control_dir() if multiplex else None
    if control is not None:
        argv += ["-o", "ControlMaster=auto", "-o", f"ControlPath={control}/%C", "-o", "ControlPersist=120"]
    if target.key_file:
        argv += ["-i", str(Path(target.key_file).expanduser()), "-o", "IdentitiesOnly=yes"]
    if target.port:
        argv += ["-p", str(target.port)]
    if target.user:
        argv += ["-l", target.user]
    for option in ssh_options:
        argv += ["-o", option]
    argv += ["--", target.host]

    def run(command: str, input: bytes | None = None, timeout: float = 60) -> tuple[int, bytes, str]:
        try:
            proc = subprocess.run(
                [*argv, command],
                input=input if input is not None else b"",
                capture_output=True,
                timeout=timeout,
                env=env,
                **({"start_new_session": True} if os.name != "nt" else {}),  # no terminal: askpass is used
            )
        except subprocess.TimeoutExpired:
            return 255, b"", "ssh timed out"
        except OSError as exc:
            return 255, b"", f"could not run ssh: {exc}"
        return proc.returncode, proc.stdout, proc.stderr.decode(errors="replace")

    return run


def _write_askpass(path: Path) -> None:
    """A script that prints the password from the environment; it holds no secret itself."""
    script = f'#!/bin/sh\nprintf \'%s\\n\' "${_PASSWORD_VAR}"\n'
    if path.exists() and path.read_text(encoding="utf-8") == script:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-8")
    os.chmod(path, 0o700)


_PROBE = r"""printf 'home=%s\n' "$HOME"
printf 'os=%s\n' "$(uname -s)"
printf 'cpus=%s\n' "$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null)"
if [ -r /proc/meminfo ]; then printf 'mem_kb=%s\n' "$(awk '/^MemTotal/{print $2}' /proc/meminfo)"
else printf 'mem_kb=%s\n' "$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 ))"; fi
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits 2>/dev/null | sed 's/^/gpu=/'
fi
"""


@dataclass(frozen=True)
class Machine:
    home: str
    os: str
    cpus: float | None
    memory_gb: float | None
    gpus: tuple[tuple[str, float | None], ...]


def parse_probe(text: str) -> Machine:
    values: dict[str, str] = {}
    gpus: list[tuple[str, float | None]] = []
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key == "gpu":
            name, _, mem = value.rpartition(",")
            try:
                vram: float | None = round(float(mem) / 1024, 1)
            except ValueError:
                vram = None
            if name.strip():
                gpus.append((name.strip(), vram))
        else:
            values[key] = value.strip()
    if not values.get("home", "").startswith("/"):
        raise InfrastructureError(f"could not read the remote machine's home directory: {text.strip()[:200]!r}")

    def number(key: str) -> float | None:
        try:
            return float(values[key])
        except (KeyError, ValueError):
            return None

    mem_kb = number("mem_kb")
    return Machine(
        home=values["home"],
        os=values.get("os", ""),
        cpus=number("cpus"),
        memory_gb=round(mem_kb / 1024**2, 1) if mem_kb else None,
        gpus=tuple(gpus),
    )


class SshProvider(Provider):
    name = "ssh"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        host: str | None = None,
        user: str | None = None,
        port: int | str | None = None,
        password: str | None = None,
        key_file: str | None = None,
        workdir: str = "~/.neocompute-ssh",
        python: str | None = None,
        max_concurrency: int = 1,
        probe_ttl: float = 600,
        ssh_binary: str = "ssh",
        ssh_options: tuple[str, ...] | list[str] = (),
        multiplex: bool = True,
        ssh: SshRunner | None = None,
    ) -> None:
        self.root = Path(root).expanduser().absolute()
        values = settings({"host": host, "user": user, "port": port, "password": password, "key_file": key_file})
        if "host" not in values:
            raise ConfigError("The ssh provider needs a host: run `ncpt login ssh` or set NEOCOMPUTE_SSH_HOST")
        self.target = SshTarget.parse(values)
        self.workdir = workdir
        self.python = python
        self.max_concurrency = max_concurrency
        self.probe_ttl = probe_ttl
        self._ssh = ssh or make_ssh_runner(
            self.target, self.root / "askpass.sh", ssh_binary, tuple(ssh_options), multiplex
        )
        self._machine: tuple[float, Machine] | None = None

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> SshProvider:
        root = options.pop("root", config.state_dir / "ssh")
        return cls(root, **options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if "host" not in settings(options):
            return "no host (run `ncpt login ssh` or set NEOCOMPUTE_SSH_HOST)"
        if options.get("ssh") is None and not shutil.which(options.get("ssh_binary", "ssh")):
            return "ssh not found"
        if settings(options).get("password") and os.name == "nt":
            return "password login needs a POSIX client; use an SSH key on Windows"
        return None

    # The machine

    async def _run(self, command: str, input: bytes | None = None, timeout: float = 60) -> tuple[int, bytes, str]:
        return await asyncio.to_thread(self._ssh, command, input, timeout)

    async def machine(self) -> Machine:
        if self._machine is None or time.monotonic() - self._machine[0] > self.probe_ttl:
            code, out, err = await self._run(_PROBE, timeout=60)
            if code != 0:
                raise InfrastructureError(f"cannot reach {self.target.label} over SSH: {err.strip()[-300:] or f'exit {code}'}")
            self._machine = (time.monotonic(), parse_probe(out.decode(errors="replace")))
        return self._machine[1]

    async def _workdir(self) -> str:
        home = (await self.machine()).home
        path = self.workdir
        if path == "~" or path.startswith("~/"):
            path = home + path[1:]
        elif not path.startswith("/"):
            path = f"{home}/{path}"
        return path.rstrip("/")

    # Discovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=True,  # if the machine has one; offers say
            custom_images=True,
            code_mounts=True,
            volumes=True,
            secrets=True,
            cancellation=True,
            logs=True,
            quota_discovery=False,
            max_timeout=None,
            max_concurrency=self.max_concurrency,
            notes=(f"Runs on {self.target.label}; CPU and memory are the whole machine's, not reserved.",),
        )

    async def offers(self) -> list[ComputeOffer]:
        machine = await self.machine()
        gpu = None
        if machine.gpus:
            vrams = [v for _, v in machine.gpus if v is not None]
            gpu = GPUOffer(type=machine.gpus[0][0], count=len(machine.gpus), vram_gb=min(vrams) if vrams else None)
        return [
            ComputeOffer(
                provider=self.name,
                name=self.target.host,
                gpu=gpu,
                cpu=machine.cpus,
                memory_gb=machine.memory_gb,
                price_per_hour=0.0,
            )
        ]

    async def store(self) -> ProviderStore:
        return ProviderStore(url=f"{await self._workdir()}/store", local=True)

    # Job lifecycle

    async def _job_dir(self, job_id: str) -> str:
        return f"{await self._workdir()}/jobs/{job_id}"

    async def _put(self, path: str, data: bytes) -> None:
        parent = path.rpartition("/")[0]
        code, _, err = await self._run(
            f"umask 077 && mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(path)}.tmp && mv {shlex.quote(path)}.tmp {shlex.quote(path)}",
            input=data,
            timeout=max(60.0, len(data) / 1_000_000),  # a slow link still gets about 1 MB/s
        )
        if code != 0:
            raise InfrastructureError(f"could not copy {path} to {self.target.label}: {err.strip()[-300:]}")

    def _launch_command(self, job_dir: str, python_version: str, timeout: int, requirements: list[str]) -> str:
        if self.python:
            run = f"{shlex.quote(self.python)} job.py"
            setup = ""
        else:
            run = f'"$UV" run --no-project --python {shlex.quote(python_version)}{bootstrap.uv_with(requirements)} python job.py'
            setup = (
                'UV=$(command -v uv 2>/dev/null || echo "$HOME/.local/bin/uv")\n'
                'if [ ! -x "$UV" ]; then\n'
                "  echo '[neocompute] installing uv'\n"
                "  (curl -LsSf https://astral.sh/uv/install.sh || wget -qO- https://astral.sh/uv/install.sh) | sh"
                " || { echo 1 > exit_code.tmp; mv exit_code.tmp exit_code; exit 1; }\n"
                '  UV="$HOME/.local/bin/uv"\n'
                "fi\n"
            )
        body = (
            f"cd {shlex.quote(job_dir)} || exit 1\n"
            "set -a; . ./env.sh; set +a; rm -f env.sh\n"
            f"{setup}"
            f'T=""; if command -v timeout >/dev/null 2>&1; then T="timeout --signal=TERM --kill-after=30 {int(timeout)}"; fi\n'
            f"$T {run}\n"
            "echo $? > exit_code.tmp; mv exit_code.tmp exit_code\n"
        )
        # setsid (Linux) gives the job its own process group, so cancel can stop all of it.
        return (
            f"cd {shlex.quote(job_dir)} && if [ -f pid ]; then exit 0; fi; "  # already started: never twice
            'S=""; if command -v setsid >/dev/null 2>&1; then S=setsid; fi; '
            f"$S nohup sh -c {shlex.quote(body)} > job.log 2>&1 < /dev/null & echo $! > pid"
        )

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        job_dir = await self._job_dir(job_id)
        requirements = bundle.requirements(workload)
        script = await asyncio.to_thread(
            bootstrap.render,
            python_version=workload.image.python_version,
            requirements=requirements,
            runtime=bundle.runtime_archive(),
            runtime_sha256=bundle.runtime_digest(),
            files=bundle.job_files(workload),
            work_dir=f"{job_dir}/work",
            output_dir=f"{job_dir}/out",
        )
        env = {"PYTHONUNBUFFERED": "1", **workload.env, **workload.secrets}
        env_file = "".join(f"{k}={shlex.quote(v)}\n" for k, v in env.items())
        await self._put(f"{job_dir}/job.py", script.encode())
        await self._put(f"{job_dir}/env.sh", env_file.encode())
        command = self._launch_command(job_dir, workload.image.python_version, workload.resources.timeout, requirements)
        code, _, err = await self._run(command, timeout=60)
        if code != 0:
            raise InfrastructureError(f"could not start the job on {self.target.label}: {err.strip()[-300:]}", job_id=job_id)
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=f"{self.target.host}:{job_id}",
            function=workload.name,
            data={"dir": job_dir, "host": self.target.host, "timeout": workload.resources.timeout, "started_at": time.time()},
        )

    async def status(self, handle: JobHandle) -> JobStatus:
        job_dir = shlex.quote(handle.data["dir"])
        code, out, err = await self._run(
            f"cd {job_dir} 2>/dev/null || {{ echo gone; exit 0; }}; "
            "if [ -f cancelled ]; then echo cancelled; "
            "elif [ -f exit_code ]; then echo exit=$(cat exit_code); "
            "elif [ -f pid ] && kill -0 $(cat pid) 2>/dev/null; then echo running; "
            "elif [ -f exit_code ]; then echo exit=$(cat exit_code); "  # it ended between the two checks
            "elif [ -f pid ]; then echo lost; else echo starting; fi",
            timeout=30,
        )
        runtime = time.time() - float(handle.data.get("started_at", time.time()))
        if code != 0:
            return JobStatus(state=JobState.RUNNING, message=f"cannot reach {self.target.label}: {err.strip()[-200:]}")
        text = out.decode(errors="replace").strip().splitlines()[-1:] or [""]
        word = text[0]
        if word == "running" or word == "starting":
            if runtime > float(handle.data.get("timeout", 0)) + _EXIT_GRACE:  # the machine has no `timeout`
                await self._stop(handle)
                return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, message="timed out", runtime_seconds=runtime)
            return JobStatus(state=JobState.RUNNING)
        if word == "cancelled":
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED)
        if word == "gone":
            return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message="job directory missing on the machine")
        if word == "lost":
            return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, message="job process ended without an exit code")
        try:
            exit_code = int(word.removeprefix("exit="))
        except ValueError:
            return JobStatus(state=JobState.RUNNING, message=f"unexpected status {word[:100]!r}")
        if exit_code == 0:
            return JobStatus(state=JobState.SUCCEEDED, exit_code=0)
        if exit_code == 124:
            return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, exit_code=124, message="timed out")
        message = "the machine's Python does not match the client's" if exit_code == _PYTHON_MISMATCH else f"exit code {exit_code}"
        return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, exit_code=exit_code, message=message)

    async def logs(self, handle: JobHandle) -> str:
        code, out, _ = await self._run(f"tail -c 1000000 {shlex.quote(handle.data['dir'])}/job.log 2>/dev/null", timeout=60)
        return out.decode(errors="replace") if code == 0 else ""

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        found: dict[str, bytes] = {}
        for name in names:
            if name.startswith("/") or ".." in name.split("/"):
                continue
            path = f"{handle.data['dir']}/out/{name}"
            code, out, _ = await self._run(f"cat {shlex.quote(path)}", timeout=300)
            if code == 0:
                found[name] = out
        return found

    async def _stop(self, handle: JobHandle) -> None:
        await self._run(
            f"cd {shlex.quote(handle.data['dir'])} 2>/dev/null || exit 0; touch cancelled; "
            "P=$(cat pid 2>/dev/null) || exit 0; "
            'kill -TERM -- "-$P" 2>/dev/null || { pkill -TERM -P "$P" 2>/dev/null; kill -TERM "$P" 2>/dev/null; }; true',
            timeout=30,
        )

    async def cancel(self, handle: JobHandle) -> None:
        if (await self.status(handle)).state.is_terminal:
            return
        await self._stop(handle)

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        await self._run(f"rm -rf {shlex.quote(handle.data['dir'])}", timeout=60)


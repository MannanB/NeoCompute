"""Thunder Compute provider: one on-demand GPU instance per job, over SSH.

Thunder Compute rents GPU virtual machines (``t4``, ``a100``, ``a100xl``,
``h100``) by the hour. There is no free tier and no job API, so this
adapter drives the instance API that the ``tnr`` CLI uses
(``https://api.thundercompute.com:8443``):

1. create an instance with the ``base`` template and save its SSH key;
2. once it is ``RUNNING``, start the bootstrap script over SSH under
   ``nohup``, wrapped in ``timeout``. ``uv`` installs the requested Python
   version, so the job does not depend on the image's Python;
3. poll the exit file over SSH; when the job ends, **delete the instance**.

Billing runs while the instance exists. The instance is deleted when the
client sees the job end, on ``cancel`` and on ``cleanup``. If no client is
polling, the instance shuts itself down after the job (``sudo shutdown``),
which stops compute but may still bill storage until ``ncpt cleanup``
deletes it. Every offer is paid, so ``free_only`` rejects this provider;
set ``free_only=False`` to use it.

Thunder publishes no price API. Offers carry ``prices`` from the options
(USD per hour per GPU type); without them the cost is unknown and offers
are rejected even with ``free_only`` off, unless ``allow_unknown_prices``
is set.

Job files travel through ``Config.storage``, which must be reachable from
the internet; its credentials are written to the instance over SSH.

Options: ``token`` (default ``TNR_API_TOKEN`` or ``~/.thunder/token``),
``prices`` ({"t4": ..., "a100": ...}), ``allow_unknown_prices`` (False),
``gpus`` (types to offer), ``cpu_cores`` (4), ``disk_size_gb`` (100),
``template`` ("base"), ``max_concurrency`` (2), ``ssh_binary`` ("ssh").
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from neocompute._http import ssl_context
from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers.base import Provider
from neocompute.runtime import bootstrap
from neocompute.storage import ArtifactStore, Storage, open_storage

if TYPE_CHECKING:
    from neocompute.config import Config

BASE_URL = "https://api.thundercompute.com:8443"
# GPU type -> VRAM in GB, as the tnr CLI lists them.
GPUS: dict[str, tuple[str, float]] = {"t4": ("T4", 16), "a100": ("A100", 40), "a100xl": ("A100", 80), "h100": ("H100", 80)}
_REMOTE_DIR = "neocompute"
_EXIT_FILE = f"{_REMOTE_DIR}/exit_code"
_LOG_FILE = f"{_REMOTE_DIR}/job.log"
_START_GRACE = 900.0  # seconds an instance may take to reach RUNNING before the job counts as failed


def _token_from_disk() -> str | None:
    path = Path.home() / ".thunder" / "token"
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


class ThunderApi:
    """The few instance endpoints this adapter needs (standard library HTTP)."""

    def __init__(self, token: str, base_url: str = BASE_URL) -> None:
        self.token = token
        self.base_url = base_url

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30, context=ssl_context()) as response:
                text = response.read().decode()
        except urllib.error.HTTPError as exc:
            raise InfrastructureError(f"Thunder API {method} {path}: HTTP {exc.code} {exc.read().decode()[:300]}") from exc
        return json.loads(text) if text else None

    def list_instances(self) -> dict[str, dict[str, Any]]:
        return self._request("GET", "/instances/list") or {}

    def create_instance(self, *, cpu_cores: int, gpu_type: str, template: str, num_gpus: int, disk_size_gb: int) -> dict[str, Any]:
        """Returns ``identifier``, ``uuid`` and ``key`` (the instance's private SSH key)."""
        return self._request(
            "POST",
            "/instances/create",
            {"cpu_cores": cpu_cores, "gpu_type": gpu_type, "template": template, "num_gpus": num_gpus, "disk_size_gb": disk_size_gb},
        )

    def delete_instance(self, identifier: str) -> None:
        self._request("POST", f"/instances/{identifier}/delete")


class SshRunner(Protocol):
    def __call__(self, host: str, key_file: Path, command: str, timeout: float) -> tuple[int, str]: ...


def make_ssh_runner(ssh_binary: str, known_hosts: Path) -> SshRunner:
    def run(host: str, key_file: Path, command: str, timeout: float) -> tuple[int, str]:
        argv = [
            ssh_binary, "-i", str(key_file), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={known_hosts}",
            f"ubuntu@{host}", command,
        ]  # fmt: skip
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 255, "ssh timed out"
        return proc.returncode, (proc.stdout + proc.stderr).decode(errors="replace")

    return run


class ThunderProvider(Provider):
    name = "thunder"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        token: str | None = None,
        prices: dict[str, float] | None = None,
        allow_unknown_prices: bool = False,
        gpus: tuple[str, ...] | list[str] = tuple(GPUS),
        cpu_cores: int = 4,
        disk_size_gb: int = 100,
        template: str = "base",
        max_concurrency: int = 2,
        ssh_binary: str = "ssh",
        storage: Storage | None = None,
        api: Any = None,
        ssh: SshRunner | None = None,
    ) -> None:
        unknown = [g for g in gpus if g not in GPUS]
        if unknown:
            raise ConfigError(f"Unknown Thunder GPU types {unknown}; known: {', '.join(GPUS)}")
        self.root = Path(root).expanduser().absolute()
        self.token = token
        self.prices = {k.lower(): float(v) for k, v in (prices or {}).items()}
        if any(v <= 0 for v in self.prices.values()):  # would rank a paid machine as free
            raise ConfigError("Thunder Compute prices must be positive USD per hour; it has no free tier")
        self.allow_unknown_prices = allow_unknown_prices
        self.gpus = tuple(gpus)
        self.cpu_cores = cpu_cores
        self.disk_size_gb = disk_size_gb
        self.template = template
        self.max_concurrency = max_concurrency
        self._storage = storage
        self._api = api
        self._ssh = ssh or make_ssh_runner(ssh_binary, self.root / "known_hosts")

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> ThunderProvider:
        root = options.pop("root", config.state_dir / "thunder")
        storage = open_storage(config.storage, **config.storage_options) if config.storage else None
        return cls(root, storage=storage, **options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if not (options.get("token") or os.environ.get("TNR_API_TOKEN") or _token_from_disk()):
            return "no credentials (run `ncpt login thunder` or set TNR_API_TOKEN)"
        if options.get("ssh") is None and not shutil.which(options.get("ssh_binary", "ssh")):
            return "ssh not found"
        return None

    @property
    def api(self) -> Any:
        if self._api is None:
            token = self.token or os.environ.get("TNR_API_TOKEN") or _token_from_disk()
            if not token:
                raise ConfigError("No Thunder Compute token")
            self._api = ThunderApi(token)
        return self._api

    def storage(self) -> Storage:
        if self._storage is None or not self._storage.remote_accessible:
            raise ConfigError(
                "The thunder provider moves job files through storage: set Config.storage to an "
                "s3:// or hf://buckets/... URL"
            )
        return self._storage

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
            quota_discovery=False,
            max_timeout=None,
            max_concurrency=self.max_concurrency,
            notes=(
                "Paid per hour while the instance exists; deleted when the job ends.",
                "No price API: set the 'prices' option.",
            ),
        )

    async def offers(self) -> list[ComputeOffer]:
        self.storage()
        offers = []
        for gpu in self.gpus:
            model, vram = GPUS[gpu]
            price = self.prices.get(gpu)
            if price is None and not self.allow_unknown_prices:
                continue
            offers.append(
                ComputeOffer(
                    provider=self.name,
                    name=gpu,
                    gpu=GPUOffer(type=model, count=1, vram_gb=vram),
                    cpu=float(self.cpu_cores),
                    memory_gb=float(self.cpu_cores * 8),
                    price_per_hour=price,
                )
            )
        return offers

    # Job lifecycle

    def _key_file(self, job_id: str) -> Path:
        return self.root / "keys" / job_id

    def _state_file(self, job_id: str) -> Path:
        return self.root / "jobs" / f"{job_id}.json"

    def _read_state(self, job_id: str) -> dict[str, Any]:
        path = self._state_file(job_id)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _write_state(self, job_id: str, **fields: Any) -> dict[str, Any]:
        state = {**self._read_state(job_id), **fields}
        path = self._state_file(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)
        return state

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        storage = self.storage()
        prefix = f"jobs/{job_id}"
        files = await asyncio.to_thread(bundle.job_files, workload)
        await asyncio.gather(*(storage.put(f"{prefix}/{name}", data) for name, data in files.items()))
        runtime = await ArtifactStore(storage).put(bundle.runtime_archive(), suffix=".zip")
        requirements = bundle.requirements(workload, storage.remote_requirements())
        script = bootstrap.render(
            python_version=workload.image.python_version,
            requirements=requirements,
            runtime_url=runtime.url,
            runtime_sha256=runtime.sha256,
            job_url=storage.url_for(prefix),
            storage_options=storage.remote_options(),
        )
        try:
            created = await asyncio.to_thread(
                self.api.create_instance,
                cpu_cores=self.cpu_cores,
                gpu_type=offer.name,
                template=self.template,
                num_gpus=1,
                disk_size_gb=self.disk_size_gb,
            )
        except Exception as exc:
            await storage.delete_prefix(prefix)
            raise InfrastructureError(f"Thunder Compute could not create an instance: {exc}", job_id=job_id) from exc
        key = self._key_file(job_id)
        key.parent.mkdir(parents=True, exist_ok=True)
        key.touch(mode=0o600)
        key.write_text(created["key"], encoding="utf-8")
        env = {"PYTHONUNBUFFERED": "1", **workload.env, **storage.remote_secrets(), **workload.secrets}
        self._write_state(
            job_id,
            identifier=str(created["identifier"]),
            created_at=time.time(),
            started=False,
            script=script,
            env=env,
            python=workload.image.python_version,
            requirements=requirements,
            timeout=workload.resources.timeout,
        )
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=str(created["identifier"]),
            function=workload.name,
            data={"prefix": prefix, "gpu": offer.name},
        )

    def _launch_command(self, state: dict[str, Any]) -> str:
        exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in state["env"].items())
        run = (
            f"timeout --signal=TERM --kill-after=30 {int(state['timeout'])} "
            f"$HOME/.local/bin/uv run --no-project --python {shlex.quote(state['python'])}"
            f"{bootstrap.uv_with(state.get('requirements', []))} "
            f"python -c {shlex.quote(state['script'])}"
        )
        body = (
            f"cd ~/{_REMOTE_DIR} && "
            "(command -v ~/.local/bin/uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh) && "
            f"env {exports} {run}; echo $? > ~/{_EXIT_FILE}; sudo shutdown -h +2"
        )
        return f"mkdir -p ~/{_REMOTE_DIR} && nohup sh -c {shlex.quote(body)} > ~/{_LOG_FILE} 2>&1 < /dev/null &"

    async def _instance(self, identifier: str) -> dict[str, Any] | None:
        instances = await asyncio.to_thread(self.api.list_instances)
        return instances.get(identifier)

    async def status(self, handle: JobHandle) -> JobStatus:
        state = self._read_state(handle.job_id)
        if "result" in state:
            return JobStatus.model_validate(state["result"])
        instance = await self._instance(handle.provider_job_id)
        if instance is None:
            return await self._finish(handle, state, None, "instance disappeared")
        if instance.get("status") != "RUNNING" or not instance.get("ip"):
            if time.time() - state.get("created_at", time.time()) > _START_GRACE and not state.get("started"):
                return await self._finish(handle, state, None, f"instance stuck in {instance.get('status')}")
            return JobStatus(state=JobState.PENDING, message=f"instance {instance.get('status')}")
        host, key = str(instance["ip"]), self._key_file(handle.job_id)
        if not state.get("started"):
            code, out = await asyncio.to_thread(self._ssh, host, key, self._launch_command(state), 60)
            if code != 0:  # sshd may not be up yet
                return JobStatus(state=JobState.PENDING, message=f"waiting for SSH: {out.strip()[:200]}")
            state = self._write_state(handle.job_id, started=True, started_at=time.time())
            return JobStatus(state=JobState.RUNNING)
        code, out = await asyncio.to_thread(self._ssh, host, key, f"cat ~/{_EXIT_FILE} 2>/dev/null || echo running", 30)
        text = out.strip().splitlines()[-1] if out.strip() else ""
        if code != 0 or text == "running" or not text.lstrip("-").isdigit():
            return JobStatus(state=JobState.RUNNING)
        return await self._finish(handle, state, int(text), None, host)

    async def _finish(
        self, handle: JobHandle, state: dict[str, Any], exit_code: int | None, problem: str | None, host: str | None = None
    ) -> JobStatus:
        """Record the outcome, keep the log, and delete the instance (billing stops)."""
        runtime = time.time() - state["started_at"] if state.get("started_at") else None
        if host is not None:
            _, log = await asyncio.to_thread(self._ssh, host, self._key_file(handle.job_id), f"tail -c 1000000 ~/{_LOG_FILE}", 60)
            log_path = self.root / "logs" / f"{handle.job_id}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(log, encoding="utf-8")
        if exit_code == 0:
            status = JobStatus(state=JobState.SUCCEEDED, exit_code=0, runtime_seconds=runtime)
        elif exit_code == 124:
            status = JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, exit_code=124, message="timed out", runtime_seconds=runtime)
        else:
            status = JobStatus(
                state=JobState.FAILED,
                failure=FailureKind.INFRASTRUCTURE,
                exit_code=exit_code,
                message=problem or f"exit code {exit_code}",
                runtime_seconds=runtime,
            )
        if state.get("cancelled"):
            status = JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, runtime_seconds=runtime)
        await self._delete_instance(handle)
        self._write_state(handle.job_id, result=status.model_dump(mode="json"), env={}, script="")
        return status

    async def _delete_instance(self, handle: JobHandle) -> None:
        try:
            await asyncio.to_thread(self.api.delete_instance, handle.provider_job_id)
        except InfrastructureError as exc:
            if "404" not in str(exc):
                raise
        self._key_file(handle.job_id).unlink(missing_ok=True)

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
        saved = self.root / "logs" / f"{handle.job_id}.log"
        if saved.exists():
            return saved.read_text(encoding="utf-8")
        instance = await self._instance(handle.provider_job_id)
        if not instance or not instance.get("ip") or not self._key_file(handle.job_id).exists():
            return ""
        _, out = await asyncio.to_thread(
            self._ssh, str(instance["ip"]), self._key_file(handle.job_id), f"tail -c 1000000 ~/{_LOG_FILE}", 60
        )
        return out

    async def cancel(self, handle: JobHandle) -> None:
        state = self._read_state(handle.job_id)
        if "result" in state:
            return
        self._write_state(handle.job_id, cancelled=True)
        await self._finish(handle, {**state, "cancelled": True}, None, "cancelled")

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        await self._delete_instance(handle)
        await self.storage().delete_prefix(handle.data["prefix"])
        self._state_file(handle.job_id).unlink(missing_ok=True)
        (self.root / "logs" / f"{handle.job_id}.log").unlink(missing_ok=True)

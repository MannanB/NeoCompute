"""The provider interface and the contract every provider meets.

A provider runs ``Workload``s. It must be able to find a job again from its
``JobHandle`` alone, even in a new client process.

The contract
------------

The same code behaves the same way on every provider. So each one:

* supports custom images, code mounts, volumes, secrets, cancellation and logs
  (only the local provider may lack custom images: it runs in your own environment);
* reaches your home storage (``Config.home``) from its jobs, so writable
  volumes and checkpoints live in one place no matter where a job runs and
  failover can resume anywhere;
* passes the conformance suite in ``tests/contract.py``: results, logs,
  application errors, cancellation, writable volumes and checkpoints.

The scheduler never places a job on a remote provider that can't reach the home.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from neocompute.core.job import JobHandle, JobStatus
from neocompute.core.resources import Capabilities, ComputeOffer
from neocompute.core.workload import Workload
from neocompute.errors import UnsupportedCapabilityError

if TYPE_CHECKING:
    from neocompute.config import Config
    from neocompute.core.quota import QuotaPolicy
    from neocompute.storage import Storage


@dataclass(frozen=True)
class ProviderStore:
    """Storage that belongs to a provider and outlives its jobs (e.g. a Modal Volume).

    Only a cache: source volumes are built once per provider and kept here.
    Writable volumes live in the home, or in ``Provider.volume_storage`` when a
    volume asks for it (``Volume(on=...)``); checkpoints always live in the home.
    """

    url: str
    """Where jobs on the provider reach it: a path or an fsspec URL."""
    options: dict[str, Any] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict)
    """Credentials jobs need to reach it (sent through the provider's secrets)."""
    requirements: tuple[str, ...] = ()
    local: bool = False
    """``url`` is a path on the job's machine: builds are used in place."""
    client_url: str | None = None
    """How this machine reaches the same storage, if it can."""
    client_options: dict[str, Any] = field(default_factory=dict)


class Provider(ABC):
    name: ClassVar[str]
    local_filesystem: ClassVar[bool] = False
    """Jobs run on this machine and can read its files (only the local provider)."""

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> Provider:
        """Build an instance from ``config.providers[name]``."""
        return cls(**options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        """``None`` if usable here, else why not (SDK missing, no credentials). Must be cheap and offline."""
        return None

    # Discovery

    @abstractmethod
    def capabilities(self) -> Capabilities: ...

    @abstractmethod
    async def offers(self) -> list[ComputeOffer]: ...

    def quota_policies(self) -> list[QuotaPolicy]:
        """Free credits that offers draw on through ``ComputeOffer.quota``."""
        return []

    async def live_usage(self) -> dict[str, float]:
        """Usage per quota name in the current window, if the provider reports it."""
        return {}

    async def billing(self) -> dict[str, float] | None:
        """This billing period's account totals, if the provider reports them.

        Keys: ``used_usd`` (metered), ``credits_usd`` (covered by credits of any kind) and
        ``billed_usd`` (charged). Display only: quota decisions use ``live_usage``.
        """
        return None

    async def store(self) -> ProviderStore | None:
        """The provider's own persistent storage, if it has one: a cache for source-volume builds."""
        return None

    def volume_storage(self) -> Storage | None:
        """Storage of the provider's own that can hold writable volumes (``Volume(on=<name>)``), if any.

        Its jobs reach it fastest; jobs elsewhere reach it with your login for this provider.
        """
        return None

    def validate(self, workload: Workload) -> None:
        """Raise ``UnsupportedCapabilityError`` if the workload needs an unsupported feature."""
        caps = self.capabilities()
        missing: list[str] = []
        if workload.resources.gpu and not caps.gpu:
            missing.append("GPUs")
        if workload.image.pip_packages and not caps.custom_images:
            missing.append("installing pip packages")
        if workload.image.system_setup and not caps.system_packages:
            missing.append("apt_install / run_commands (no root there)")
        if workload.image.base_image and not caps.registry_images:
            missing.append(f"container images (Image.from_registry({workload.image.base_image!r}))")
        if workload.image.mounts and not caps.code_mounts:
            missing.append("code mounts")
        if workload.volumes and not caps.volumes:
            missing.append("volumes")
        if workload.secrets and not caps.secrets:
            missing.append("secrets")
        if caps.max_timeout is not None and workload.resources.timeout > caps.max_timeout:
            missing.append(f"timeouts over {caps.max_timeout}s")
        if missing:
            raise UnsupportedCapabilityError(f"Provider {self.name!r} does not support: {', '.join(missing)}")

    # Job lifecycle

    @abstractmethod
    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        """Start the workload on ``offer``. Submitting the same ``job_id`` twice must not start it twice
        where the provider makes that possible."""

    @abstractmethod
    async def status(self, handle: JobHandle) -> JobStatus: ...

    async def wait(self, handle: JobHandle, timeout: float | None = None, poll_interval: float = 1.0) -> JobStatus:
        """Poll until the job ends or ``timeout`` passes; returns the last status seen."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        delay = min(0.05, poll_interval)
        while True:
            status = await self.status(handle)
            if status.state.is_terminal:
                return status
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return status
                delay = min(delay, remaining)
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, poll_interval)

    @abstractmethod
    async def logs(self, handle: JobHandle) -> str: ...

    @abstractmethod
    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        """Read output files back. Missing files are left out of the result."""

    @abstractmethod
    async def cancel(self, handle: JobHandle) -> None:
        """Stop the job. Does nothing if it already ended. Raises
        ``UnsupportedCapabilityError`` if the provider cannot cancel."""

    @abstractmethod
    async def cleanup(self, handle: JobHandle) -> None:
        """Release everything the job holds; cancels it first if it is still running and cancellable."""

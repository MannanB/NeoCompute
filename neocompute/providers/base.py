"""The provider interface.

A provider runs ``Workload``s. It must be able to find a job again from its
``JobHandle`` alone, even in a new client process.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, ClassVar

from neocompute.core.job import JobHandle, JobStatus
from neocompute.core.resources import Capabilities, ComputeOffer
from neocompute.core.workload import Workload
from neocompute.errors import UnsupportedCapabilityError

if TYPE_CHECKING:
    from neocompute.config import Config


class Provider(ABC):
    name: ClassVar[str]

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> Provider:
        """Build an instance from ``config.providers[name]``."""
        return cls(**options)

    # Discovery

    @abstractmethod
    def capabilities(self) -> Capabilities: ...

    @abstractmethod
    async def offers(self) -> list[ComputeOffer]: ...

    def validate(self, workload: Workload) -> None:
        """Raise ``UnsupportedCapabilityError`` if the workload needs an unsupported feature."""
        caps = self.capabilities()
        missing: list[str] = []
        if workload.resources.gpu and not caps.gpu:
            missing.append("GPUs")
        if workload.image.pip_packages and not caps.custom_images:
            missing.append("installing pip packages")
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
    async def submit(self, workload: Workload, job_id: str) -> JobHandle:
        """Start the workload. Submitting the same ``job_id`` twice must not start it twice."""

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
        """Stop the job. Does nothing if it already ended."""

    @abstractmethod
    async def cleanup(self, handle: JobHandle) -> None:
        """Release everything the job holds; cancels it first if it is still running."""

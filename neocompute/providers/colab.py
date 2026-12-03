"""Google Colab: investigated, not supported.

Colab offers free GPU runtimes, and Google publishes a command-line client
(``google-colab-cli``: ``colab new``, ``colab exec``, ``colab run``) that can
drive a runtime without the notebook UI. Using it as an automated job
backend would still break Colab's terms for free runtimes. The Colab FAQ
(https://research.google.com/colaboratory/faq.html) lists, among activities
disallowed on runtimes "running free of charge, without a positive Colab
compute unit balance":

* "remote control such as SSH shells, remote desktops";
* "bypassing the notebook UI to interact primarily via a web UI";
* "running distributed computing workers".

A neocompute provider is exactly a remote, UI-less worker, so neocompute
does not automate free Colab runtimes. Paid runtimes (with compute units)
are not restricted in the same way, but the CLI's terms and quotas for
unattended use were not verifiable when this was written, so they are not
automated either.

The provider is registered so that ``neocompute providers`` shows why it
is unavailable instead of leaving it out silently. Its ``availability``
always returns the reason, so the scheduler never uses it.
"""

from __future__ import annotations

from typing import Any, NoReturn

from neocompute.core.job import JobHandle, JobStatus
from neocompute.core.resources import Capabilities, ComputeOffer
from neocompute.core.workload import Workload
from neocompute.errors import UnsupportedCapabilityError
from neocompute.providers.base import Provider

REASON = (
    "not supported: Colab's terms forbid remote control and distributed-computing "
    "workers on free runtimes (see neocompute/providers/colab.py)"
)


class ColabProvider(Provider):
    name = "colab"

    def __init__(self, **_: Any) -> None:
        pass

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        return REASON

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=False,
            custom_images=False,
            code_mounts=False,
            volumes=False,
            secrets=False,
            cancellation=False,
            logs=False,
            quota_discovery=False,
            max_concurrency=0,
            notes=(REASON,),
        )

    async def offers(self) -> list[ComputeOffer]:
        return []

    def _refuse(self) -> NoReturn:
        raise UnsupportedCapabilityError(f"Colab is {REASON}")

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        self._refuse()

    async def status(self, handle: JobHandle) -> JobStatus:
        self._refuse()

    async def logs(self, handle: JobHandle) -> str:
        self._refuse()

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        self._refuse()

    async def cancel(self, handle: JobHandle) -> None:
        self._refuse()

    async def cleanup(self, handle: JobHandle) -> None:
        self._refuse()

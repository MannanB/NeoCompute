"""Attaching volumes and checkpoints to a workload before it is submitted.

Each attempt of a call gets its own ``context.json`` input: the call and
job ids, the attempt number, the volumes to sync and the checkpoint prefix.
The workload is extended per provider because what the job can reach
depends on where it runs: the local provider shares this machine's
filesystem, remote providers need storage that is reachable from
anywhere, and storage credentials travel only through a provider's secret
mechanism.
"""

from __future__ import annotations

import asyncio
import json
import secrets as _secrets
from pathlib import Path

from neocompute.config import Config
from neocompute.core.workload import Workload
from neocompute.errors import UnsupportedCapabilityError
from neocompute.providers.base import Provider
from neocompute.runtime.context import CONTEXT_FILE
from neocompute.storage import Storage, open_storage


def new_call_id() -> str:
    return f"call-{_secrets.token_hex(8)}"


def shared_storage(config: Config) -> Storage:
    """``config.storage``, or a directory in the state dir that only local jobs can reach."""
    if config.storage:
        return open_storage(config.storage, **config.storage_options)
    return open_storage(str(Path(config.state_dir) / "storage"))


def storage_reach(provider: Provider, storage: Storage) -> str | None:
    """``None`` if jobs on ``provider`` can use ``storage``, else why not."""
    if provider.local_filesystem:
        return None
    if not storage.remote_accessible:
        return f"storage {storage.url} is on this machine; set Config.storage to s3://, gs:// or hf://buckets/..."
    reason = storage.reachable_from(provider.name)
    if reason is not None:
        return reason
    if storage.remote_secrets() and not provider.capabilities().secrets:
        return f"storage {storage.url} needs credentials and {provider.name!r} cannot receive secrets"
    return None


def volume_url(storage: Storage, name: str) -> str:
    return storage.url_for(f"volumes/{name}")


def checkpoint_url(storage: Storage, call_id: str) -> str:
    return storage.url_for(f"checkpoints/{call_id}")


async def attach(
    workload: Workload,
    *,
    provider: Provider,
    storage: Storage,
    call_id: str,
    job_id: str,
    attempt: int,
) -> Workload:
    """Return ``workload`` with ``context.json`` and whatever the job needs to reach storage."""
    reason = storage_reach(provider, storage)
    if workload.volumes and reason is not None:
        raise UnsupportedCapabilityError(f"Provider {provider.name!r} cannot use volumes: {reason}")
    spec: dict[str, object] = {"call_id": call_id, "job_id": job_id, "attempt": attempt}
    update: dict[str, object] = {}
    if reason is None:
        spec["storage_options"] = storage.remote_options()
        spec["checkpoint_url"] = checkpoint_url(storage, call_id)
        spec["volumes"] = [
            {"name": v.name, "target": v.target, "url": volume_url(storage, v.name), "read_only": v.read_only}
            for v in workload.volumes
        ]
        await asyncio.to_thread(storage._prepare)  # e.g. create the bucket before the job writes to it
        update["secrets"] = {**storage.remote_secrets(), **workload.secrets}
        if not provider.local_filesystem:
            packages = list(workload.image.pip_packages)
            packages += [p for p in storage.remote_requirements() if p not in packages]
            update["image"] = workload.image.model_copy(update={"pip_packages": tuple(packages)})
    update["inputs"] = {**workload.inputs, CONTEXT_FILE: json.dumps(spec).encode()}
    return workload.model_copy(update=update)

"""Attaching volumes and checkpoints to a workload before it is submitted.

Each attempt of a call gets its own ``context.json`` input: the call and
job ids, the attempt number, the volumes to mount and the checkpoint
location. What a job can use depends on where it runs:

* writable volumes and checkpoints go to the home storage if the provider
  can reach it, otherwise to the provider's own store;
* source volumes are kept in the provider's store if it has one, and are
  built in the job otherwise;
* local data for a source volume is copied to the provider's store if this
  machine can reach it, else to the home, else sent inside the job bundle.

Credentials travel only through the provider's secret mechanism.
"""

from __future__ import annotations

import asyncio
import json
import secrets as _secrets
from pathlib import Path
from typing import Any

from neocompute.config import Config
from neocompute.core import volumes as cv
from neocompute.core.workload import VolumeMount, Workload
from neocompute.errors import UnsupportedCapabilityError
from neocompute.providers.base import Provider, ProviderStore
from neocompute.runtime import volumes as rv
from neocompute.runtime.context import CONTEXT_FILE
from neocompute.storage import Storage, open_storage


def new_call_id() -> str:
    return f"call-{_secrets.token_hex(8)}"


def home_storage(config: Config) -> Storage | None:
    return open_storage(config.storage, **config.storage_options) if config.storage else None


def shared_storage(config: Config) -> Storage:
    """The home storage, or a directory in the state dir that only local jobs can reach."""
    return home_storage(config) or open_storage(str(Path(config.state_dir) / "storage"))


def storage_reach(provider: Provider, storage: Storage) -> str | None:
    """``None`` if jobs on ``provider`` can use ``storage``, else why not."""
    if provider.local_filesystem:
        return None
    if not storage.remote_accessible:
        return f"storage {storage.url} is on this machine; set Config.home to hf://buckets/..., gs:// or s3://"
    reason = storage.reachable_from(provider.name)
    if reason is not None:
        return reason
    if storage.remote_secrets() and not provider.capabilities().secrets:
        return f"storage {storage.url} needs credentials and {provider.name!r} cannot receive secrets"
    return None


def _join(url: str, key: str) -> str:
    return f"{url.rstrip('/')}/{key}"


def volume_keys(workload: Workload, config: Config) -> list[str]:
    """Registry keys of what jobs of ``workload`` would like to find already on a provider."""
    keys = []
    for volume in workload.volumes:
        if volume.key:
            keys.append(volume.key)
        elif not config.storage:
            keys.append(f"w:{volume.name}")  # writable without a home: each provider has its own copy
    return keys


class _Needs:
    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.packages: list[str] = []

    def add(self, secrets: dict[str, str], packages: list[str] | tuple[str, ...]) -> None:
        self.secrets.update(secrets)
        self.packages += [p for p in packages if p not in self.packages]


async def _ship_local(
    volume: VolumeMount,
    source: dict[str, Any],
    provider: Provider,
    store: ProviderStore | None,
    home: Storage | None,
    home_reason: str | None,
    inputs: dict[str, bytes],
    needs: _Needs,
) -> dict[str, Any]:
    path = Path(source.pop("path"))
    key = str(volume.key)
    if store is not None and store.client_url is not None:
        await asyncio.to_thread(cv.publish_local, path, store.client_url, store.client_options, key)
        source["from"] = {"url": _join(store.url, f"sources/{key}"), "options": store.options}
    elif home is not None and home_reason is None:
        await asyncio.to_thread(home._prepare)
        await asyncio.to_thread(cv.publish_local, path, home.url, home.options, key)
        source["from"] = {"url": home.url_for(f"sources/{key}"), "options": home.remote_options()}
        needs.add(home.remote_secrets(), home.remote_requirements())
    else:
        data = await asyncio.to_thread(rv.pack_tree, path)
        if len(data) > cv.INLINE_LIMIT:
            raise UnsupportedCapabilityError(
                f"{provider.name!r} cannot receive local data for volume {volume.name!r} "
                f"({len(data) >> 20} MB packed): set Config.home so it can be shipped through it"
            )
        name = f"volume-{key[:16]}.tar.gz"
        inputs[name] = data
        source["inline"] = name
    return source


async def attach(
    workload: Workload,
    *,
    provider: Provider,
    config: Config,
    call_id: str,
    job_id: str,
    attempt: int,
) -> Workload:
    """Return ``workload`` with ``context.json`` and whatever the job needs to reach its storage."""
    home = home_storage(config)
    home_reason = "no home storage is set (Config.home)" if home is None else storage_reach(provider, home)
    store = await provider.store()
    needs = _Needs()
    inputs: dict[str, bytes] = {}
    if home is not None and home_reason is None:
        await asyncio.to_thread(home._prepare)  # e.g. create the bucket before the job writes to it

    def use_home() -> dict[str, Any]:
        assert home is not None
        needs.add(home.remote_secrets(), home.remote_requirements())
        return home.remote_options()

    def use_store() -> dict[str, Any]:
        assert store is not None
        needs.add(store.secrets, store.requirements)
        return store.options

    mounts: list[dict[str, Any]] = []
    for volume in workload.volumes:
        entry: dict[str, Any] = {"name": volume.name, "target": volume.target}
        if volume.writable:
            if home is not None and home_reason is None:
                entry.update(kind="writable", url=home.url_for(f"volumes/{volume.name}"), options=use_home())
            elif store is not None:
                entry.update(kind="writable", url=_join(store.url, f"volumes/{volume.name}"), options=use_store())
            else:
                raise UnsupportedCapabilityError(
                    f"{provider.name!r} cannot keep writable volume {volume.name!r}: {home_reason}, "
                    "and it has no storage of its own"
                )
        else:
            source = dict(volume.source or {})
            describe = source.pop("describe", None)
            if source["kind"] == "local":
                source = await _ship_local(volume, source, provider, store, home, home_reason, inputs, needs)
            elif source["kind"] == "fn":
                name = f"volume-{str(volume.key)[:16]}.pkl"
                inputs[name] = volume.payload or b""
                source["payload"] = name
            elif source["kind"] == "hf":
                needs.add({}, ["huggingface_hub"])
            elif source["kind"] == "url":
                needs.add({}, cv.url_requirements(source["url"]))
            entry.update(kind="source", key=volume.key, source=source, describe=describe, store=None)
            if store is not None:
                entry["store"] = {"url": store.url, "options": use_store(), "local": store.local}
        mounts.append(entry)

    checkpoint = None
    if home is not None and home_reason is None:
        checkpoint = {"url": home.url_for(f"checkpoints/{call_id}"), "options": use_home()}
    elif store is not None:
        checkpoint = {"url": _join(store.url, f"checkpoints/{call_id}"), "options": use_store()}
    if mounts or checkpoint:
        needs.add({}, ["fsspec"])

    spec = {"call_id": call_id, "job_id": job_id, "attempt": attempt, "checkpoint": checkpoint, "volumes": mounts}
    update: dict[str, Any] = {
        "inputs": {**workload.inputs, **inputs, CONTEXT_FILE: json.dumps(spec).encode()},
        "secrets": {**needs.secrets, **workload.secrets},
    }
    if not provider.local_filesystem and needs.packages:
        packages = list(workload.image.pip_packages)
        packages += [p for p in needs.packages if p not in packages]
        update["image"] = workload.image.model_copy(update={"pip_packages": tuple(packages)})
    return workload.model_copy(update=update)


async def delete_checkpoints(config: Config, provider: Provider, call_id: str) -> None:
    """Remove a finished call's checkpoints from wherever this machine can reach them."""
    home = home_storage(config)
    if home is not None and storage_reach(provider, home) is None:
        await home.delete_prefix(f"checkpoints/{call_id}")
        return
    store = await provider.store()
    if store is not None and store.client_url is not None:
        fs, root = rv.fs_for(_join(store.client_url, f"checkpoints/{call_id}"), store.client_options)
        await asyncio.to_thread(lambda: fs.rm(root, recursive=True) if fs.exists(root) else None)

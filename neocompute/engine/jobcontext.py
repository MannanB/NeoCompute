"""Attaching volumes and checkpoints to a workload before it is submitted.

Each attempt of a call gets its own ``context.json`` input: the call and
job ids, the attempt number, the volumes to mount and the checkpoint
location.

Everything that must outlive a job lives in one place, the home storage
(``Config.home``): writable volumes, checkpoints, and local data shipped to
remote jobs. Without a configured home, the home is a directory under the
state dir that only local jobs can reach, and no remote provider runs jobs
(see ``storage_reach``).

A provider's own store (a Modal Volume, an SSH machine's disk) is only a
cache: source volumes are built there once and reused. It never holds data
you would lose by switching provider.

A writable volume can instead live in one provider's own storage
(``Volume("ckpts", on="modal")``) or in any other storage URL. Jobs on that
provider reach it from inside its network; jobs elsewhere reach it with your
login for it, sent as a secret, so switching provider never moves the data.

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
from neocompute.errors import ConfigError, UnsupportedCapabilityError
from neocompute.providers import available_providers, get_provider
from neocompute.providers.base import Provider, ProviderStore
from neocompute.runtime.context import CONTEXT_FILE
from neocompute.storage import Storage, open_storage


def new_call_id() -> str:
    return f"call-{_secrets.token_hex(8)}"


def local_home_dir(config: Config) -> Path:
    """The home when none is configured: a directory only local jobs can reach."""
    return Path(config.state_dir) / "storage"


def home_storage(config: Config) -> Storage:
    """The home storage: ``Config.home``, or ``local_home_dir`` if it is not set."""
    if config.home:
        return open_storage(config.home, **config.storage_options)
    return open_storage(str(local_home_dir(config)))


HOME_HINT = "run `ncpt home s3://bucket/prefix` (or gs://..., hf://buckets/...)"


def storage_reach(provider: Provider, storage: Storage) -> str | None:
    """``None`` if jobs on ``provider`` can use ``storage``, else why not."""
    if provider.local_filesystem:
        return None
    if not storage.remote_accessible:
        return f"needs a home its jobs can reach: {HOME_HINT}"
    reason = storage.reachable_from(provider.name)
    if reason is not None:
        return reason
    return None


HOME = "home"
"""``Volume(on="home")``: the home, even when ``Config.volumes_on`` says otherwise."""
_URL_OWNERS = {"modal://": "modal", "hf://buckets/": "huggingface", "gs://": "gcp", "gcs://": "gcp"}


def volume_owner(on: str | None) -> str | None:
    """The provider whose storage ``Volume(on=...)`` names, if any. Offline."""
    if not on or on == HOME:
        return None
    if "://" not in on:
        return on if on in available_providers() else "local"
    return next((owner for prefix, owner in _URL_OWNERS.items() if on.startswith(prefix)), None)


def volume_storage(on: str | None, config: Config) -> Storage:
    """Where a writable volume with ``on`` lives: the home, a provider's own storage, or a storage URL."""
    if not on or on == HOME:
        return home_storage(config)
    if on in available_providers():
        storage = get_provider(on, config).volume_storage()
        if storage is None:
            raise ConfigError(
                f"{on!r} has no storage of its own for volumes; use a storage URL instead (on='s3://...', 'modal://...')"
            )
        return storage
    if config.home and on.rstrip("/") == config.home.rstrip("/"):
        return home_storage(config)
    return open_storage(on)


def volume_owners(workload: Workload) -> list[str]:
    """For each writable volume that lives in a provider's storage, that provider."""
    return [owner for v in workload.volumes if v.writable and (owner := volume_owner(v.on)) is not None]


def _join(url: str, key: str) -> str:
    return f"{url.rstrip('/')}/{key}"


def volume_keys(workload: Workload) -> list[str]:
    """Registry keys of what jobs of ``workload`` would like to find already on a provider."""
    return [volume.key for volume in workload.volumes if volume.key]


class _Needs:
    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.packages: list[str] = []

    def add(self, secrets: dict[str, str], packages: list[str] | tuple[str, ...]) -> None:
        self.secrets.update(secrets)
        self.packages += [p for p in packages if p not in self.packages]


async def _ship_local(
    volume: VolumeMount, source: dict[str, Any], store: ProviderStore | None, home: Storage, needs: _Needs
) -> dict[str, Any]:
    """Upload local data once (it is named by its contents), to the provider's cache if this machine can
    write there, else to the home."""
    path = Path(source.pop("path"))
    key = str(volume.key)
    if store is not None and store.client_url is not None:
        await asyncio.to_thread(cv.publish_local, path, store.client_url, store.client_options, key)
        source["from"] = {"url": _join(store.url, f"sources/{key}"), "options": store.options}
    else:
        await asyncio.to_thread(cv.publish_local, path, home.url, home.options, key)
        source["from"] = {"url": home.url_for(f"sources/{key}"), "options": home.remote_options()}
        needs.add(home.remote_secrets(), home.remote_requirements())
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
    problem = storage_reach(provider, home)
    if problem is not None:
        raise UnsupportedCapabilityError(f"{provider.name!r} {problem}")
    store = await provider.store()
    needs = _Needs()
    inputs: dict[str, bytes] = {}
    await asyncio.to_thread(home._prepare)  # e.g. create the bucket before the job writes to it

    def use_home() -> dict[str, Any]:
        needs.add(home.remote_secrets_for(provider.name), home.remote_requirements())
        return home.remote_options()

    async def use_volume_storage(volume: VolumeMount) -> tuple[str, dict[str, Any]]:
        if not volume.on:
            return home.url_for(f"volumes/{volume.name}"), use_home()
        storage = await asyncio.to_thread(volume_storage, volume.on, config)
        if not provider.local_filesystem:
            reason = (
                "is on this machine" if not storage.remote_accessible else storage.reachable_from(provider.name)
            )
            if reason is not None:
                raise UnsupportedCapabilityError(f"{provider.name!r} can't reach volume {volume.name!r} ({storage.url}): {reason}")
        await asyncio.to_thread(storage._prepare)
        needs.add(storage.remote_secrets_for(provider.name), storage.remote_requirements())
        return storage.url_for(f"volumes/{volume.name}"), storage.remote_options()

    def use_store() -> dict[str, Any]:
        assert store is not None
        needs.add(store.secrets, store.requirements)
        return store.options

    mounts: list[dict[str, Any]] = []
    for volume in workload.volumes:
        entry: dict[str, Any] = {"name": volume.name, "target": volume.target}
        if volume.writable:
            url, options = await use_volume_storage(volume)
            entry.update(kind="writable", url=url, options=options)
        else:
            source = dict(volume.source or {})
            describe = source.pop("describe", None)
            if source["kind"] == "local":
                source = await _ship_local(volume, source, store, home, needs)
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

    checkpoint = {"url": home.url_for(f"checkpoints/{call_id}"), "options": use_home()}

    spec = {
        "call_id": call_id,
        "job_id": job_id,
        "attempt": attempt,
        "checkpoint": checkpoint,
        "volumes": mounts,
        "home": {"url": home.url, "options": use_home()},
        "function": workload.name,
    }
    update: dict[str, Any] = {
        "inputs": {**workload.inputs, **inputs, CONTEXT_FILE: json.dumps(spec).encode()},
        "secrets": {**needs.secrets, **workload.secrets},
    }
    if not provider.local_filesystem and needs.packages:
        packages = list(workload.image.pip_packages)
        packages += [p for p in needs.packages if p not in packages]
        update["image"] = workload.image.model_copy(update={"pip_packages": tuple(packages)})
    return workload.model_copy(update=update)


async def delete_checkpoints(config: Config, call_id: str) -> None:
    """Remove a finished call's checkpoints from the home."""
    await home_storage(config).delete_prefix(f"checkpoints/{call_id}")

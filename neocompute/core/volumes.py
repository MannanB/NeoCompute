"""Volumes on the client: sources, their identity, and shipping local data.

A source is one of:

* ``"hf://org/model@rev"``, ``"hf://datasets/org/name@rev"``,
  ``"hf://spaces/org/name"``: a Hugging Face repo snapshot;
* any other URL fsspec can read (``https://``, ``s3://``, ``gs://``,
  ``hf://buckets/...``): a file, or a directory's contents;
* a local path: data on this machine, shipped to the provider;
* a function ``fn(dest: Path)`` that fills ``dest``; it runs in the job.

A build is identified by a key: a hash of the source with its revision
pinned (a Hugging Face branch resolves to its current commit, a local
directory to a hash of its contents, a function to its source code). A new
key means a new build.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from neocompute.config import Config
from neocompute.runtime import serialization
from neocompute.runtime import volumes as rv

log = logging.getLogger("neocompute.volumes")

_HF_TYPES = {"datasets": "dataset", "spaces": "space", "models": "model"}
_SHA = re.compile(r"^[0-9a-f]{40}$")
_PIN_TTL = 600.0
_pins: dict[tuple[str, str, str | None], tuple[float, str | None]] = {}
INLINE_LIMIT = 64 * 1024 * 1024  # local data sent inside the job bundle when nothing else can carry it


def parse_source(source: str | os.PathLike[str] | Callable[..., Any]) -> dict[str, Any]:
    if callable(source):
        return {"kind": "fn"}
    text = os.fspath(source)
    if isinstance(source, os.PathLike) or "://" not in text:
        path = Path(text).expanduser().absolute()
        if not path.exists():
            raise FileNotFoundError(f"Volume source {text!r} does not exist")
        return {"kind": "local", "path": str(path)}
    if text.startswith("hf://") and not text.startswith("hf://buckets/"):
        rest, revision = text[len("hf://") :], None
        if "@" in rest:
            rest, revision = rest.rsplit("@", 1)
        parts = rest.strip("/").split("/")
        repo_type = "model"
        if parts and parts[0] in _HF_TYPES:
            repo_type = _HF_TYPES[parts[0]]
            parts = parts[1:]
        if len(parts) != 2 or not all(parts):
            raise ValueError(f"Expected hf://[datasets/|spaces/]owner/name[@revision], got {text!r}")
        return {"kind": "hf", "repo": "/".join(parts), "repo_type": repo_type, "revision": revision}
    return {"kind": "url", "url": text}


def describe(source: dict[str, Any], fn: Callable[..., Any] | None = None) -> str:
    kind = source["kind"]
    if kind == "hf":
        prefix = "" if source["repo_type"] == "model" else source["repo_type"] + "s/"
        rev = f"@{source['revision']}" if source.get("revision") else ""
        return f"hf://{prefix}{source['repo']}{rev}"
    if kind == "url":
        return source["url"]
    if kind == "local":
        return source["path"]
    return f"{getattr(fn, '__module__', '?')}.{getattr(fn, '__qualname__', 'function')}"


def _pin_hf(source: dict[str, Any]) -> str | None:
    revision = source.get("revision")
    if revision and _SHA.match(revision):
        return revision
    cache_key = (source["repo"], source["repo_type"], revision)
    cached = _pins.get(cache_key)
    if cached and time.monotonic() - cached[0] < _PIN_TTL:
        return cached[1]
    try:
        from huggingface_hub import HfApi

        sha = HfApi().repo_info(source["repo"], repo_type=source["repo_type"], revision=revision).sha
    except Exception as exc:  # offline, or huggingface_hub missing: key on the name as given
        log.debug("Could not pin %s: %s", source["repo"], exc)
        sha = revision
    _pins[cache_key] = (time.monotonic(), sha)
    return sha


def _signature(path: Path) -> str:
    h = hashlib.sha256()
    files = [(path.name, path)] if path.is_file() else rv.walk_files(path)
    for relative, file in files:
        st = file.stat()
        h.update(f"{relative}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def local_digest(path: Path, state_dir: Path) -> str:
    """Content hash of a local file or directory, cached while its files' sizes and times are unchanged."""
    from neocompute.runtime.context import tree_digest

    cache_file = state_dir / "volume-digests.json"
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    signature = _signature(path)
    hit = cache.get(str(path))
    if hit and hit.get("signature") == signature:
        return str(hit["digest"])
    digest = tree_digest(path)
    cache[str(path)] = {"signature": signature, "digest": digest}
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache), encoding="utf-8")
    tmp.replace(cache_file)
    return digest


def _fn_identity(fn: Callable[..., Any]) -> str:
    try:
        return f"{fn.__module__}.{fn.__qualname__}\n{inspect.getsource(fn)}"
    except (OSError, TypeError, AttributeError):
        return hashlib.sha256(serialization.dumps(fn)).hexdigest()


def resolve(source: dict[str, Any], fn: Callable[..., Any] | None, config: Config) -> tuple[dict[str, Any], str, bytes | None]:
    """(pinned source, build key, pickled function or None)."""
    pinned = dict(source)
    payload = None
    if pinned["kind"] == "hf":
        pinned["revision"] = _pin_hf(pinned)
        identity: Any = {k: pinned[k] for k in ("kind", "repo", "repo_type", "revision")}
    elif pinned["kind"] == "url":
        identity = {"kind": "url", "url": pinned["url"]}
    elif pinned["kind"] == "local":
        identity = {"kind": "local", "digest": local_digest(Path(pinned["path"]), config.state_dir)}
    else:
        assert fn is not None
        payload = serialization.dumps(fn)
        identity = {"kind": "fn", "code": _fn_identity(fn)}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:32]
    return pinned, key, payload


def url_requirements(url: str) -> list[str]:
    """Packages a job needs to read ``url`` with fsspec."""
    scheme = url.split("://", 1)[0].lower() if "://" in url else "file"
    extra = {
        "http": ["aiohttp"],
        "https": ["aiohttp"],
        "s3": ["s3fs"],
        "gs": ["gcsfs"],
        "gcs": ["gcsfs"],
        "hf": ["huggingface_hub"],
        "az": ["adlfs"],
        "abfs": ["adlfs"],
    }.get(scheme, [])
    return ["fsspec", *extra]


def publish_local(path: Path, url: str, options: dict[str, Any], key: str) -> None:
    """Copy local data to ``<url>/sources/<key>`` as a ready build, unless it is already there."""
    fs, root = rv.fs_for(url, options)
    build_root = f"{root.rstrip('/')}/sources/{key}"
    if rv.build_ready(fs, build_root) is not None:
        return
    if path.is_dir():
        rv.publish_build(path, fs, build_root, {"source": str(path)})
        return
    with tempfile.TemporaryDirectory(prefix="neocompute-volume-") as tmp:
        (Path(tmp) / path.name).write_bytes(path.read_bytes())
        rv.publish_build(Path(tmp), fs, build_root, {"source": str(path)})


def local_store_dir(config: Config) -> Path:
    """The local provider's store, and where writable volumes live without a home."""
    return config.state_dir / "store"


def volume_log(name: str, config: Config) -> tuple[rv.VolumeLog, str]:
    """The writable volume ``name`` as this machine sees it: in the home, else the local copy."""
    if config.storage:
        from neocompute.storage import open_storage

        storage = open_storage(config.storage, **config.storage_options)
        storage._prepare()
        url = storage.url_for(f"volumes/{name}")
        fs, root = rv.fs_for(url, storage.options)
    else:
        path = local_store_dir(config) / "volumes" / name
        url = str(path)
        fs, root = rv.fs_for(url, {})
    return rv.VolumeLog(fs, root), url

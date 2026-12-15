"""Turn a workload into files a remote worker can run.

A job bundle is a flat set of files: the workload's inputs (``payload.pkl``),
``manifest.json``, and one deterministic archive per code mount, so equal
directories give equal bytes and the same hash. Providers move the bundle
however suits them: as call arguments (Modal), inlined in a script (SSH)
or through the home (everyone else).
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import os
import tarfile
import zipfile
from functools import lru_cache
from pathlib import Path

import cloudpickle

from neocompute.core.workload import Mount, Workload
from neocompute.runtime.worker import MANIFEST_FILE

_PACKAGE_DIR = Path(__file__).resolve().parent.parent
_FIXED_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


def _ignored(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(name, p) for p in patterns)


def tree_size(root: Path, ignore: tuple[str, ...], stop: int) -> int:
    """Bytes ``archive_mount`` would read from ``root``; gives up counting once over ``stop``."""
    total = 0
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not _ignored(d, ignore)]
        for name in files:
            path = Path(folder, name)
            if not _ignored(name, ignore) and path.is_file():
                total += path.stat().st_size
                if total > stop:
                    return total
    return total


def archive_mount(mount: Mount) -> bytes:
    """A deterministic archive of a mount: a ``.tar.gz`` for directories, raw bytes for files."""
    source = Path(mount.source)
    if not mount.is_dir:
        return source.read_bytes()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=6, format=tarfile.PAX_FORMAT) as tar:
        for root, dirs, files in os.walk(source):
            dirs[:] = sorted(d for d in dirs if not _ignored(d, mount.ignore))
            for name in sorted(files):
                if _ignored(name, mount.ignore):
                    continue
                path = Path(root, name)
                if not path.is_file():
                    continue
                info = tar.gettarinfo(str(path), arcname=path.relative_to(source).as_posix())
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o755 if os.access(path, os.X_OK) else 0o644
                with open(path, "rb") as f:
                    tar.addfile(info, f)
    data = bytearray(buffer.getvalue())
    data[4:8] = b"\x00\x00\x00\x00"  # gzip mtime field, for reproducible bytes
    return bytes(data)


@lru_cache(maxsize=1)
def runtime_archive() -> bytes:
    """The neocompute package as a zip that can be put on ``sys.path`` (zipimport)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(_PACKAGE_DIR.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            arcname = Path("neocompute", path.relative_to(_PACKAGE_DIR)).as_posix()
            info = zipfile.ZipInfo(arcname, date_time=_FIXED_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes())
    return buffer.getvalue()


def runtime_digest() -> str:
    return hashlib.sha256(runtime_archive()).hexdigest()


def requirements(workload: Workload, extra: list[str] | None = None) -> list[str]:
    """pip requirements for a remote worker: the client's cloudpickle version, the image's packages and ``extra``."""
    reqs = [f"cloudpickle=={cloudpickle.__version__}", *workload.image.pip_packages, *(extra or [])]
    seen: list[str] = []
    for req in reqs:
        if req not in seen:
            seen.append(req)
    return seen


def setup_spec(workload: Workload) -> dict[str, object]:
    """What the bootstrap does before installing packages (see ``neocompute.runtime.bootstrap``)."""
    image = workload.image
    return {"apt": list(image.apt_packages), "commands": list(image.commands), "uv": image.use_uv}


def job_files(workload: Workload) -> dict[str, bytes]:
    """The inputs, ``manifest.json`` and mount archives for ``workload``."""
    files = dict(workload.inputs)
    mounts = []
    for mount in workload.image.mounts:
        data = archive_mount(mount)
        digest = hashlib.sha256(data).hexdigest()[:24]
        name = f"mounts/{digest}" + (".tar.gz" if mount.is_dir else "")
        files[name] = data
        mounts.append(
            {"target": mount.target, "archive": name, "kind": "dir" if mount.is_dir else "file", "python_path": mount.python_path}
        )
    manifest = {
        "version": 1,
        "name": workload.name,
        "python_version": workload.image.python_version,
        "inputs": sorted(workload.inputs),
        "outputs": list(workload.outputs),
        "env": dict(workload.env),
        "mounts": mounts,
        "workdir": workload.image.workdir,
    }
    files[MANIFEST_FILE] = json.dumps(manifest, sort_keys=True).encode()
    return files

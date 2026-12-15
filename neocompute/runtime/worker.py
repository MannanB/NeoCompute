"""Worker runtime: runs one serialized function call.

Usage::

    python -m neocompute.runtime.worker [--job-dir DIR]
    python -m neocompute.runtime.worker --job-url URL [--output-dir DIR]

With ``--job-dir`` (default ``$NEOCOMPUTE_JOB_DIR`` or the current
directory) the job's files are already in place. With ``--job-url`` they
are downloaded from storage through fsspec, and ``result.pkl`` is uploaded
back when the call ends.

Job directory protocol:

* ``payload.pkl``: function, args and kwargs (required);
* ``manifest.json``: environment variables and code-mount archives
  (optional; providers that place mounts themselves omit it);
* ``result.pkl``: written by the worker, a dict with ``ok`` and either
  ``value`` or the failure details (``stage``, ``exc_type``, ``message``,
  ``traceback``, ``exception``).

Stages: ``prepare`` (environment setup and volume download; an
infrastructure problem), ``build`` (a volume's source function raised),
``load``, ``execute`` and ``serialize`` (application problems), and
``commit`` (the final commit of writable volumes). ``interrupted`` means the
machine asked the job to stop first (see ``neocompute.runtime.interrupt``).

``context.json`` (optional) names the logical call, the volumes to sync and
the checkpoint location; see ``neocompute.runtime.context``.

Exit code: 0 on success, 143 if interrupted and 1 on any other failure. In
``--job-url`` mode, 0 means a result was delivered, whatever it says, and 143
still means interrupted. A missing result means the worker
never finished, which the client treats as an infrastructure failure.

This module needs only the standard library and cloudpickle (plus fsspec
and its backend for ``--job-url``).
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import io
import json
import os
import shutil
import signal
import sys
import tarfile
import tempfile
import threading
import time
import traceback
from pathlib import Path, PurePosixPath
from typing import Any

from neocompute.runtime import context, interrupt, serialization, stream, volumes
from neocompute.runtime.paths import ENV_PATH_MAP

PAYLOAD_FILE = "payload.pkl"
RESULT_FILE = "result.pkl"
MANIFEST_FILE = "manifest.json"
ENV_JOB_DIR = "NEOCOMPUTE_JOB_DIR"
ENV_STORAGE_OPTIONS = "NEOCOMPUTE_STORAGE_OPTIONS"
CANCEL_FILE = "cancel"
"""Written next to the job's files to stop it, on providers with no way to stop a job."""
ENV_WATCH_CANCEL = "NEOCOMPUTE_WATCH_CANCEL"
CANCEL_POLL_SECONDS, CANCEL_GRACE = 10.0, 30.0
FS_DIR = "fs"
ENV_STREAM = "NEOCOMPUTE_STREAM"
"""Set for ``remote_gen`` calls: the items a generator yields go to the home as they come."""


async def _await(value: Any) -> Any:
    return await value


def _failure(stage: str, exc: BaseException) -> dict[str, Any]:
    exc_bytes: bytes | None
    try:
        exc_bytes = serialization.dumps(exc)
        serialization.loads(exc_bytes)  # many exception classes pickle but cannot unpickle
    except Exception:
        exc_bytes = None
    return {
        "ok": False,
        "stage": stage,
        "exc_type": f"{type(exc).__module__}.{type(exc).__qualname__}",
        "message": str(exc),
        "traceback": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
        "exception": exc_bytes,
    }


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _safe_join(root: Path, relative: str) -> Path:
    dest = (root / relative).resolve()
    if not dest.is_relative_to(root.resolve()):
        raise ValueError(f"Path escapes job directory: {relative!r}")
    return dest


def _extract_mount(job_dir: Path, mount: dict[str, Any]) -> tuple[str, Path]:
    """Place a code mount at its target, or inside the job directory if the target is not writable."""
    target = mount["target"]
    data = _read_ref(job_dir, mount["archive"])
    inside = job_dir / FS_DIR / PurePosixPath(target).relative_to("/")
    # On Windows a target like /src would land at the drive root (C:\\src): always use the job directory.
    candidates = [inside] if os.name == "nt" else [Path(target), inside]
    last_error: Exception | None = None
    for dest in candidates:
        try:
            if mount["kind"] == "file":
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            else:
                dest.mkdir(parents=True, exist_ok=True)
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                    if hasattr(tarfile, "data_filter"):
                        tar.extractall(dest, filter="data")
                    else:  # Python < 3.10.12 / 3.11.4: check paths by hand
                        for member in tar.getmembers():
                            _safe_join(dest, member.name)
                        tar.extractall(dest)
            return target, dest
        except OSError as exc:
            last_error = exc
    raise OSError(f"Could not place mount {target}: {last_error}")


def _read_ref(job_dir: Path, ref: str) -> bytes:
    if "://" in ref:
        import fsspec

        options = json.loads(os.environ.get(ENV_STORAGE_OPTIONS, "{}"))
        with fsspec.open(ref, "rb", **options) as f:
            return f.read()
    return _safe_join(job_dir, ref).read_bytes()


def prepare(job_dir: Path) -> None:
    """Apply ``manifest.json`` (environment variables, code mounts) and ``context.json`` (volumes)."""
    manifest_path = job_dir / MANIFEST_FILE
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    os.environ.update(manifest.get("env", {}))
    path_map = json.loads(os.environ.get(ENV_PATH_MAP, "{}"))
    for mount in manifest.get("mounts", []):
        target, dest = _extract_mount(job_dir, mount)
        if dest != Path(target):
            path_map[target] = str(dest)
        if mount.get("python_path") and str(dest.parent) not in sys.path:
            sys.path.insert(0, str(dest.parent))
    ctx = context.load(job_dir)
    if ctx is not None:
        path_map.update(ctx.mount_volumes(job_dir, job_dir / FS_DIR))
    if path_map:
        os.environ[ENV_PATH_MAP] = json.dumps(path_map)
    for entry in manifest.get("python_path", []):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    workdir = manifest.get("workdir")
    if workdir:
        place = Path(path_map.get(workdir, workdir))
        try:
            place.mkdir(parents=True, exist_ok=True)
        except OSError:
            place = job_dir / FS_DIR / PurePosixPath(workdir).relative_to("/")
            place.mkdir(parents=True, exist_ok=True)
            path_map[workdir] = str(place)
            os.environ[ENV_PATH_MAP] = json.dumps(path_map)
        os.chdir(place)


def run(job_dir: Path) -> int:
    """Run the call in ``job_dir`` and write ``result.pkl``. Returns the exit code."""
    with interrupt.guard():
        return _run(job_dir, job_dir / RESULT_FILE)


def _run(job_dir: Path, result_path: Path) -> int:
    stage = "prepare"
    try:
        prepare(job_dir)
        stage = "load"
        fn, args, kwargs = serialization.loads_call((job_dir / PAYLOAD_FILE).read_bytes())
        stage = "execute"
        value = fn(*args, **kwargs)
        if inspect.isawaitable(value):
            value = asyncio.run(_await(value))
        if inspect.isgenerator(value) or inspect.isasyncgen(value):
            if not os.environ.get(ENV_STREAM):
                raise TypeError("The function returned a generator: call it with remote_gen()")
            value = stream.publish(value, context.current())
        interrupt.disarm()
    except BaseException as exc:  # includes SystemExit raised by user code
        interrupt.disarm()
        ctx = context.current() if stage == "execute" else None
        if ctx is not None:  # keep what the function wrote, as a container shutdown would
            try:
                ctx.finish()
            except Exception as commit_exc:
                print(f"[neocompute] could not commit volumes: {commit_exc}", flush=True)
        if interrupt.requested():  # whatever was raised, the machine stopping is the cause
            _write(result_path, serialization.dumps(_failure("interrupted", exc)))
            return interrupt.EXIT_INTERRUPTED
        if isinstance(exc, volumes.SourceBuildError):  # the user's source function raised
            stage, exc = "build", exc.__cause__ or exc
        _write(result_path, serialization.dumps(_failure(stage, exc)))
        return 1

    ctx = context.current()
    try:
        data = serialization.dumps({"ok": True, "value": value, "checkpointed": bool(ctx and ctx.checkpointed)})
    except BaseException as exc:
        _write(result_path, serialization.dumps(_failure("serialize", exc)))
        return 1

    if ctx is not None:
        try:
            ctx.finish()
        except BaseException as exc:
            _write(result_path, serialization.dumps(_failure("commit", exc)))
            return 1
    _write(result_path, data)
    return 0


def _watch_cancel(fs: Any, path: str) -> None:
    """Stop this process when ``path`` appears: politely first, so volumes are committed."""
    while True:
        try:
            fs.cat_file(path)
            break
        except Exception:  # not there, or the storage is briefly unreachable
            time.sleep(CANCEL_POLL_SECONDS)
    print("[neocompute] cancelled", flush=True)
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(CANCEL_GRACE)
    os._exit(interrupt.EXIT_INTERRUPTED)


def run_remote(
    *,
    job_url: str | None = None,
    files: dict[str, bytes] | None = None,
    work_dir: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    storage_options: dict[str, Any] | None = None,
) -> int:
    """Fetch a job from storage or ``files``, run it, and deliver ``result.pkl``. Returns 0 if a result was delivered, or 143 if
    the machine interrupted the call."""
    job_dir = Path(work_dir or tempfile.mkdtemp(prefix="neocompute-job-"))
    job_dir.mkdir(parents=True, exist_ok=True)
    if storage_options:
        os.environ[ENV_STORAGE_OPTIONS] = json.dumps(storage_options)
    fs = root = None
    if job_url:
        import fsspec

        fs, root = fsspec.core.url_to_fs(job_url, **(storage_options or {}))
        manifest = json.loads(fs.cat_file(f"{root}/{MANIFEST_FILE}"))
        (job_dir / MANIFEST_FILE).write_bytes(json.dumps(manifest).encode())
        names = list(manifest.get("inputs", [PAYLOAD_FILE]))
        names += [m["archive"] for m in manifest.get("mounts", []) if "://" not in m["archive"]]
        for name in names:
            dest = _safe_join(job_dir, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(fs.cat_file(f"{root}/{name}"))
    for name, data in (files or {}).items():
        dest = _safe_join(job_dir, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    if fs is not None and os.environ.get(ENV_WATCH_CANCEL):
        threading.Thread(target=_watch_cancel, args=(fs, f"{root}/{CANCEL_FILE}"), name="neocompute-cancel", daemon=True).start()
    os.environ[ENV_JOB_DIR] = str(job_dir)
    code = run(job_dir)
    result = job_dir / RESULT_FILE
    if not result.exists():
        return 1
    if fs is not None:
        fs.pipe_file(f"{root}/{RESULT_FILE}", result.read_bytes())
    if output_dir:
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(result, Path(output_dir) / RESULT_FILE)
    return code if code == interrupt.EXIT_INTERRUPTED else 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="neocompute.runtime.worker")
    parser.add_argument("--job-dir", default=os.environ.get(ENV_JOB_DIR, "."))
    parser.add_argument("--job-url")
    parser.add_argument("--output-dir")
    args = parser.parse_args(argv)
    if args.job_url:
        options = json.loads(os.environ.get(ENV_STORAGE_OPTIONS, "{}"))
        code = run_remote(job_url=args.job_url, output_dir=args.output_dir, storage_options=options)
    else:
        code = run(Path(args.job_dir))
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)


if __name__ == "__main__":
    main()

"""Worker runtime: runs one serialized function call in a job directory.

Usage: ``python -m neocompute.runtime.worker [--job-dir DIR]``. The directory
defaults to ``$NEOCOMPUTE_JOB_DIR``, then the current directory.

Protocol:

* reads ``payload.pkl`` (function, args, kwargs);
* writes ``result.pkl``, a dict with ``ok`` and either ``value`` or the
  failure details (``stage``, ``exc_type``, ``message``, ``traceback``,
  ``exception``);
* exits 0 on success and 1 on an application failure.

If no ``result.pkl`` exists after the process ends, the worker never
finished: the client treats that as an infrastructure failure.
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from pathlib import Path
from typing import Any

from neocompute.runtime import serialization

PAYLOAD_FILE = "payload.pkl"
RESULT_FILE = "result.pkl"
ENV_JOB_DIR = "NEOCOMPUTE_JOB_DIR"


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


def run(job_dir: Path) -> int:
    result_path = job_dir / RESULT_FILE
    try:
        fn, args, kwargs = serialization.loads_call((job_dir / PAYLOAD_FILE).read_bytes())
    except BaseException as exc:
        _write(result_path, serialization.dumps(_failure("load", exc)))
        return 1

    try:
        value = fn(*args, **kwargs)
    except BaseException as exc:  # includes SystemExit raised by user code
        _write(result_path, serialization.dumps(_failure("execute", exc)))
        return 1

    try:
        data = serialization.dumps({"ok": True, "value": value})
    except BaseException as exc:
        _write(result_path, serialization.dumps(_failure("serialize", exc)))
        return 1
    _write(result_path, data)
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="neocompute.runtime.worker")
    parser.add_argument("--job-dir", default=os.environ.get(ENV_JOB_DIR, "."))
    args = parser.parse_args(argv)
    sys.stdout.flush()
    code = run(Path(args.job_dir))
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)


if __name__ == "__main__":
    main()

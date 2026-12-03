"""The function neocompute deploys to Modal. Standard library only.

It receives a job bundle as a dict of files, runs the worker in a
subprocess, mirrors its output to the container log, and returns the exit
code, the output files and the captured log.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

_MAX_LOG_BYTES = 1_000_000


def run(files: dict[str, bytes], outputs: list[str]) -> dict:
    job_dir = Path(tempfile.mkdtemp(prefix="neocompute-job-"))
    for name, data in files.items():
        dest = (job_dir / name).resolve()
        if not dest.is_relative_to(job_dir.resolve()):
            raise ValueError(f"Input path escapes job directory: {name!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    env = dict(os.environ, NEOCOMPUTE_JOB_DIR=str(job_dir), PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "neocompute.runtime.worker", "--job-dir", str(job_dir)],
        cwd=job_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    captured = bytearray()
    assert proc.stdout is not None
    with proc.stdout:
        for line in proc.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.flush()
            captured += line
            if len(captured) > _MAX_LOG_BYTES:
                del captured[: len(captured) - _MAX_LOG_BYTES]
    code = proc.wait()

    found = {}
    for name in outputs:
        path = job_dir / name
        if path.is_file():
            found[name] = path.read_bytes()
    return {"exit_code": code, "outputs": found, "logs": captured.decode("utf-8", errors="replace")}

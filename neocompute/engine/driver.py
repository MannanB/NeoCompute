"""The far end of a detached run: your script, running on a machine that stays on.

``main`` is an ordinary neocompute job (see ``neocompute.engine.detached``).
It starts your script in a fresh interpreter with your configuration and
provider logins. The script then works as it does at home: it submits jobs,
waits for them, and moves them when a machine is lost. When the script ends,
calls it spawned and did not wait for are seen through to their end.

Meanwhile the run's job history and what is needed to take its jobs over are
kept in the home (``runs/<call id>/state``), encrypted with a key only the
machine that started the run has.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any

import neocompute
from neocompute._sync import run_sync
from neocompute.config import Config, configure, get_config
from neocompute.core.state import get_store
from neocompute.engine.call import FunctionCall
from neocompute.engine.jobcontext import home_storage
from neocompute.engine.refresh import refresh_unfinished
from neocompute.runtime import seal
from neocompute.runtime.paths import ENV_PATH_MAP, resolve_path
from neocompute.runtime.worker import ENV_JOB_DIR, ENV_STORAGE_OPTIONS

ENV_SPEC = "NEOCOMPUTE_DETACHED"
"""The secret that carries the configuration, logins and key of a detached run."""
PROJECT_DIR = "/neocompute/project"
SYNC_SECONDS = 20.0
STOP_GRACE = 12.0
_MAX_FILE, _MAX_FILES = 1_000_000, 50_000_000

log = logging.getLogger("neocompute.driver")


def state_key(call_id: str) -> str:
    return f"runs/{call_id}/state"


# In the job: start the script in an interpreter of its own


def _importable(scratch: Path) -> str:
    """A real directory to import neocompute from. Jobs often run it from a zip, which can't be shipped onwards."""
    package = Path(neocompute.__file__).parent
    if package.is_dir():
        return str(package.parent)
    with zipfile.ZipFile(next(p for p in package.parents if p.is_file())) as archive:
        archive.extractall(scratch / "lib")
    return str(scratch / "lib")


def main(script: str, args: list[str]) -> None:
    """Run ``script`` (relative to the project) and raise if it fails."""
    spec = os.environ.pop(ENV_SPEC)
    with tempfile.TemporaryDirectory(prefix="neocompute-run-") as scratch:
        env = {k: v for k, v in os.environ.items() if k not in (ENV_JOB_DIR, ENV_PATH_MAP, ENV_STORAGE_OPTIONS)}
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [_importable(Path(scratch)), env.get("PYTHONPATH")]))
        command = [sys.executable, "-u", "-m", "neocompute.engine.driver", scratch, script, *args]
        process = subprocess.Popen(command, cwd=resolve_path(PROJECT_DIR), env=env, stdin=subprocess.PIPE)
        try:
            assert process.stdin is not None
            process.stdin.write(spec.encode())
            process.stdin.close()
            code = process.wait()
        except BaseException:  # cancelled, timed out or losing the machine: let it save its state
            process.terminate()
            try:
                process.wait(STOP_GRACE)
            except subprocess.TimeoutExpired:
                process.kill()
            raise
    if code != 0:
        raise RuntimeError(f"{script} exited with code {code}; its output is in the log")


# In that interpreter


class StateSync:
    """Copies this run's state to the home whenever it changes."""

    def __init__(self, config: Config, call_id: str, key: bytes) -> None:
        self.config = config
        self.key = key
        self.storage = home_storage(config)
        self.path = state_key(call_id)
        self._pushed = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def _files(self) -> dict[str, bytes]:
        """What a machine taking over needs: provider job files, and the calls that can still move."""
        found, total = {}, 0
        for path in sorted(self.config.state_dir.rglob("*")):
            if not path.is_file() or path.name.startswith("state.db") or path.suffix == ".tmp":
                continue
            if path.relative_to(self.config.state_dir).parts[0] == "local":  # those jobs end with this machine
                continue
            size = path.stat().st_size
            if size <= _MAX_FILE and total + size <= _MAX_FILES:
                found[path.relative_to(self.config.state_dir).as_posix()] = path.read_bytes()
                total += size
        return found

    def push(self) -> None:
        with self._lock:
            jobs = json.dumps(get_store(self.config.state_dir).export_jobs(), sort_keys=True).encode()
            files = self._files()
            digest = hashlib.sha256(jobs)
            for name, data in files.items():
                digest.update(name.encode() + hashlib.sha256(data).digest())
            if digest.hexdigest() == self._pushed:
                return
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("jobs.json", jobs)
                for name, data in files.items():
                    archive.writestr(f"files/{name}", data)
            self.storage.fs.pipe_file(self.storage._path(self.path), seal.seal(self.key, buffer.getvalue()))
            self._pushed = digest.hexdigest()

    def safe_push(self) -> None:
        try:
            self.push()
        except Exception as exc:
            log.warning("Could not save the run's state to the home (will retry): %s", exc)

    def _loop(self) -> None:
        wait = 2.0  # the first jobs are the ones most worth knowing about
        while not self._stop.wait(wait):
            try:
                run_sync(refresh_unfinished(self.config))
            except Exception as exc:
                log.debug("Could not refresh jobs: %s", exc)
            self.safe_push()
            wait = min(wait * 1.5, SYNC_SECONDS)

    def start(self) -> None:
        threading.Thread(target=self._loop, name="neocompute-state-sync", daemon=True).start()

    def finish(self) -> None:
        self._stop.set()
        self.safe_push()


async def _see_through() -> None:
    """Wait for (and move, if their machine is lost) the calls the script spawned and left running."""
    config = get_config()
    calls = {r.call_id or r.job_id for r in get_store(config.state_dir).all_unfinished() if r.handle is not None}
    calls |= {path.stem for path in (config.state_dir / "calls").glob("*.pkl")}
    if not calls:
        return
    print(f"[neocompute] the script ended; waiting for {len(calls)} call(s) it left running", flush=True)

    async def one(call_id: str) -> None:
        try:
            await FunctionCall.from_id(call_id).get_async()
            print(f"[neocompute] {call_id} succeeded", flush=True)
        except Exception as exc:
            print(f"[neocompute] {call_id}: {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}", flush=True)

    await asyncio.gather(*(one(c) for c in sorted(calls)))


def _run_script(script: str, args: list[str]) -> int:
    path = Path(script).resolve()
    sys.argv = [str(path), *args]
    sys.path[0] = str(path.parent)
    try:
        runpy.run_path(str(path), run_name="__main__")
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            return exc.code or 0
        print(exc.code, file=sys.stderr)
        return 1
    except Exception:
        import traceback

        traceback.print_exc()
        return 1
    return 0


class _Stopped(BaseException):
    pass


def _on_stop(signum: int, frame: Any) -> None:
    raise _Stopped


def child(scratch: str, script: str, args: list[str]) -> int:
    spec = json.loads(sys.stdin.buffer.read())
    sys.stdin = open(os.devnull)
    os.environ.update(spec["env"])
    for name, text in spec["files"].items():
        path = Path(name).expanduser()
        if not path.exists():  # on a machine of yours, what is already there stays
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.touch(mode=0o600)
            path.write_text(text, encoding="utf-8")
    state_dir = Path(scratch, "state")
    for name, text in spec["state_files"].items():
        path = state_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_text(text, encoding="utf-8")
    config = configure(**spec["config"], state_dir=state_dir)
    sync = StateSync(config, spec["call_id"], base64.b64decode(spec["key"]))
    signal.signal(signal.SIGTERM, _on_stop)
    try:
        sync.start()
        code = _run_script(script, args)
        run_sync(_see_through())
        return code
    except _Stopped:
        print("[neocompute] stopped; jobs still running are taken over by the machine that started this run", flush=True)
        return 143
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        sync.finish()


if __name__ == "__main__":
    # Imported under its real name: functions pickled here must not be looked up in ``__main__``.
    from neocompute.engine import driver

    code = driver.child(sys.argv[1], sys.argv[2], sys.argv[3:])
    sys.stdout.flush()
    os._exit(code)  # background threads of provider SDKs must not keep the machine (and the bill) alive

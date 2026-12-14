"""Supervises one local job. Run as a script (by path), so it imports only the stdlib.

    python _local_launcher.py --exit-file F [--timeout S] [--on-timeout JSON] -- CMD...

Runs CMD, enforces the timeout, and writes ``{"exit_code", "timed_out"}`` to
F. F is written atomically and only when the command ends, so a missing F
after this process exits means the launcher itself was killed.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time


def _parse(argv: list[str]) -> tuple[str, float | None, list[str] | None, list[str]]:
    if "--" not in argv:
        raise SystemExit("usage: _local_launcher.py --exit-file F [--timeout S] [--on-timeout JSON] -- CMD...")
    split = argv.index("--")
    opts, cmd = argv[:split], argv[split + 1 :]
    values = dict(zip(opts[::2], opts[1::2]))
    timeout = float(values["--timeout"]) if "--timeout" in values else None
    on_timeout = json.loads(values["--on-timeout"]) if "--on-timeout" in values else None
    return values["--exit-file"], timeout, on_timeout, cmd


def main() -> None:
    exit_file, timeout, on_timeout, cmd = _parse(sys.argv[1:])
    child = subprocess.Popen(cmd)
    if os.name != "nt":  # asked to stop: pass it on, and record how the job ended
        signal.signal(signal.SIGTERM, lambda *_: child.terminate())
    timed_out = False
    try:
        code = child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        print(f"[neocompute] timeout after {timeout:g}s, stopping job", file=sys.stderr, flush=True)
        if on_timeout:
            subprocess.run(on_timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.name == "nt":  # terminate() would leave the job's own children running
            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True)
        child.terminate()
        try:
            code = child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            code = child.wait()

    tmp = exit_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"exit_code": code, "timed_out": timed_out, "finished_at": time.time()}, f)
    os.replace(tmp, exit_file)

    if timed_out and os.name != "nt":
        # Kill anything the job left behind in our process group, including us.
        try:
            os.killpg(os.getpgid(0), signal.SIGKILL)
        except OSError:
            pass
    sys.exit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    main()

"""Serving a web endpoint from a job: start the server, wait for its port, open a tunnel, keep running.

Standard library only (plus uvicorn for ASGI apps, installed in the job's image).
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from typing import Any

from neocompute.runtime.tunnel import forward

CHECK_EVERY = 5.0


def _listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_for_port(port: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not _listening(port):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Nothing listened on port {port} within {timeout:g}s")
        time.sleep(0.5)


def _start_asgi(app: Any, port: int) -> None:
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="info"))
    threading.Thread(target=server.run, name="neocompute-uvicorn", daemon=True).start()


def serve(kind: str, fn: Callable[..., Any], port: int, startup_timeout: float) -> None:
    """Run until the job is stopped (cancel, or its timeout); fail if the server stops listening."""
    if kind == "asgi":
        _start_asgi(fn(), port)
    else:
        fn()
    wait_for_port(port, startup_timeout)
    with forward(port):
        misses = 0
        while True:
            time.sleep(CHECK_EVERY)
            misses = 0 if _listening(port) else misses + 1
            if misses >= 3:
                raise RuntimeError(f"The server stopped listening on port {port}")

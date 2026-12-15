"""``nc.forward(port)``: a public HTTPS address for a port inside a job. Standard library only.

It runs a Cloudflare quick tunnel (``cloudflared tunnel --url``; no account
needed), downloaded on first use if the machine lacks it, and publishes the
address in the home so the client can read it (``FunctionCall.get_web_url()``).
Quick tunnels are meant for development and demos: the address is random and
changes on every start, and Cloudflare limits them (no Server-Sent Events,
up to 200 requests in flight). Put your own authentication in front of
anything private: anyone with the address can reach it.

``NEOCOMPUTE_TUNNEL_COMMAND`` replaces the cloudflared command (it gets the
local URL as its last argument and must print the public one).
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass

from neocompute.runtime import context

TUNNEL_PATTERN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com|https?://\S+\.(?:test|localhost)(?::\d+)?")
ENV_COMMAND = "NEOCOMPUTE_TUNNEL_COMMAND"
START_TIMEOUT = 60.0


@dataclass(frozen=True)
class Tunnel:
    url: str
    port: int

    @property
    def host(self) -> str:
        return self.url.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]

    @property
    def tls_socket(self) -> tuple[str, int]:
        return self.host, 443


def _cloudflared() -> list[str]:
    command = os.environ.get(ENV_COMMAND)
    if command:
        return shlex.split(command)
    binary = shutil.which("cloudflared")
    if binary is None:
        machine = platform.machine().lower()
        arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)
        if arch is None or platform.system() != "Linux":
            raise RuntimeError("nc.forward needs cloudflared: install it (https://github.com/cloudflare/cloudflared)")
        binary = os.path.join(tempfile.gettempdir(), "neocompute-cloudflared")
        if not os.path.exists(binary):
            url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"
            urllib.request.urlretrieve(url, binary + ".part")
            os.chmod(binary + ".part", 0o755)
            os.replace(binary + ".part", binary)
    return [binary, "tunnel", "--no-autoupdate", "--url"]


def _publish(tunnel: Tunnel | None, port: int) -> None:
    """Tell the client the address (or that it is gone). Outside a job there is no one to tell."""
    ctx = context.current()
    if ctx is None or not ctx.home_url:
        return
    fs, root = ctx.home()
    root = root.rstrip("/")
    paths = [f"{root}/tunnels/{ctx.call_id}/{port}.json"]
    if ctx.function:
        paths.append(f"{root}/web/{ctx.function}.json")
    for path in paths:
        if tunnel is None:
            with contextlib.suppress(FileNotFoundError):
                fs.rm(path)
        else:
            record = {"url": tunnel.url, "port": port, "call_id": ctx.call_id, "job_id": ctx.job_id, "t": time.time()}
            fs.pipe_file(path, json.dumps(record).encode())


@contextlib.contextmanager
def forward(port: int, *, unencrypted: bool = False, h2_enabled: bool = False) -> Iterator[Tunnel]:
    """Expose ``port`` at a public HTTPS address while the ``with`` block runs."""
    if unencrypted:
        raise NotImplementedError("Only HTTPS tunnels are supported (unencrypted=True is not)")
    process = subprocess.Popen(
        [*_cloudflared(), f"http://127.0.0.1:{port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdout is not None
        found: list[str] = []
        ready = threading.Event()

        def read() -> None:  # keep reading, or the tunnel blocks once the pipe is full
            assert process.stdout is not None
            for line in process.stdout:
                if not found:
                    match = TUNNEL_PATTERN.search(line)
                    if match:
                        found.append(match.group(0))
                        ready.set()
            ready.set()

        threading.Thread(target=read, name="neocompute-tunnel", daemon=True).start()
        if not ready.wait(START_TIMEOUT) or not found:
            raise RuntimeError("The tunnel did not give an address" + ("" if process.poll() is None else f" (exited with {process.returncode})"))
        tunnel = Tunnel(url=found[0], port=port)
        _publish(tunnel, port)
        print(f"[neocompute] port {port} is at {tunnel.url}", flush=True)
        try:
            yield tunnel
        finally:
            with contextlib.suppress(Exception):
                _publish(None, port)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()

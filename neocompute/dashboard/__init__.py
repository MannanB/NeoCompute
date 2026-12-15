"""The local dashboard: ``ncpt dashboard``.

A small standard-library HTTP server bound to 127.0.0.1 serves one page
(``static/index.html``, ``app.css``, ``app.js``) and a JSON API over ``neocompute.admin``. It never leaves this
machine. Every API request must carry the token printed in the URL the
command opens, and the ``Host`` header must name this server, so other web
pages open in the same browser cannot read or cancel your jobs.

Data comes straight from the state store; unfinished jobs are refreshed
from their providers at most every few seconds, and provider offers and
credits (which may call provider APIs) at most once a minute.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
import time
import webbrowser
from datetime import timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from neocompute import __version__, admin
from neocompute.errors import ComputeError, JobNotFoundError

log = logging.getLogger("neocompute.dashboard")

JOB_REFRESH_SECONDS = 4.0
SLOW_CACHE_SECONDS = 60.0

_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/fonts/manrope.woff2": ("fonts/manrope.woff2", "font/woff2"),  # SIL Open Font License: fonts/Manrope-OFL.txt
}
"""The page. Served without the token: it holds no data of yours."""


class _Cache:
    """Values that are slow to compute (they may call provider APIs), kept for a while.

    Concurrent requests for the same key wait for one computation instead of each
    starting their own.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._values: dict[str, tuple[float, Any]] = {}
        self._computed: dict[str, int] = {}  # times each key was computed

    def _fresh(self, key: str, ttl: float) -> tuple[bool, Any]:
        with self._lock:
            hit = self._values.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return True, hit[1]
        return False, None

    def get(self, key: str, ttl: float, compute: Callable[[], Any], force: bool = False) -> Any:
        if not force:
            found, value = self._fresh(key, ttl)
            if found:
                return value
        with self._lock:
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with self._lock:
            seen = self._computed.get(key, 0)
        with key_lock:
            with self._lock:
                hit = self._values.get(key)
                again = self._computed.get(key, 0) != seen
            if hit and again:  # computed by another request while this one waited
                return hit[1]
            if not force:
                found, value = self._fresh(key, ttl)
                if found:
                    return value
            value = compute()
            with self._lock:
                self._values[key] = (time.monotonic(), value)
                self._computed[key] = self._computed.get(key, 0) + 1
            return value


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], token: str) -> None:
        super().__init__(address, Handler)
        self.token = token
        self.cache = _Cache()
        self._refresh_lock = threading.Lock()
        self._last_refresh = 0.0

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/#token={self.token}"

    def refresh_jobs(self) -> None:
        """Refresh unfinished jobs from their providers, at most every few seconds, one caller at a time."""
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            if time.monotonic() - self._last_refresh >= JOB_REFRESH_SECONDS:
                asyncio.run(admin.refresh_unfinished())
                self._last_refresh = time.monotonic()
        except (Exception, SystemExit) as exc:  # a provider being down must not break the page
            log.debug("Refresh failed: %s", exc)
        finally:
            self._refresh_lock.release()


class Handler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "neocompute-dashboard"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        log.debug("%s - %s", self.address_string(), format % args)

    # Helpers

    def _send(self, status: int, body: bytes, content_type: str, cache: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: Any, status: int = 200) -> None:
        self._send(status, json.dumps(data, default=str).encode(), "application/json")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _host_ok(self) -> bool:
        host, port = self.server.server_address[:2]
        allowed = {f"{host}:{port}", f"localhost:{port}", f"127.0.0.1:{port}"}
        return self.headers.get("Host", "") in allowed

    def _authorized(self) -> bool:
        given = self.headers.get("X-Neocompute-Token", "")
        return secrets.compare_digest(given, self.server.token)

    # Routing

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def _handle(self, method: str) -> None:
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "unexpected Host header")
        parsed = urlparse(self.path)
        path = parsed.path
        if method == "GET" and path in _STATIC:
            name, content_type = _STATIC[path]
            body = resources.files("neocompute.dashboard").joinpath("static", *name.split("/")).read_bytes()
            return self._send(200, body, content_type, cache=name.startswith("fonts/"))
        if not path.startswith("/api/"):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        if not self._authorized():
            return self._error(HTTPStatus.UNAUTHORIZED, "missing or wrong token; open the URL the command printed")
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        parts = [unquote(p) for p in path.split("/")[2:] if p]
        try:
            self._api(method, parts, query)
        except JobNotFoundError as exc:
            self._error(HTTPStatus.NOT_FOUND, f"not found: {exc}")
        except (ComputeError, ValueError) as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            log.exception("Dashboard API error")
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"{type(exc).__name__}: {exc}")
        except SystemExit as exc:  # a provider SDK called exit(): answer instead of dropping the connection
            log.warning("A provider library tried to exit (%s) during %s", exc.code, path)
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"a provider library tried to exit (code {exc.code})")

    def _api(self, method: str, parts: list[str], query: dict[str, str]) -> None:
        cache = self.server.cache
        force = query.get("refresh") == "1"
        match (method, parts):
            case ("GET", ["health"]):
                self._json({"ok": True, "version": __version__})
            case ("GET", ["summary"]):
                self.server.refresh_jobs()
                self._json(admin.summary())
            case ("GET", ["jobs"]):
                self.server.refresh_jobs()
                limit = int(min(max(_number(query.get("limit"), 200), 1), 5000))
                self._json(
                    admin.list_jobs(
                        state=query.get("state") or None,
                        provider=query.get("provider") or None,
                        function=query.get("function") or None,
                        limit=limit,
                    )
                )
            case ("GET", ["jobs", identifier]):
                self._json(asyncio.run(admin.job_detail(identifier)))
            case ("GET", ["jobs", identifier, "logs"]):
                text = asyncio.run(admin.job_logs(identifier))
                self._json({"logs": text[-500_000:], "truncated": len(text) > 500_000})
            case ("POST", ["jobs", identifier, "cancel"]):
                self._json(asyncio.run(admin.cancel_job(identifier)))
            case ("POST", ["cleanup"]):
                days = max(_number(query.get("older_than_days"), 7), 0)
                self._json({"cleaned": asyncio.run(admin.cleanup(older_than=timedelta(days=days)))})
            case ("GET", ["providers"]):
                self._json(cache.get("providers", SLOW_CACHE_SECONDS, lambda: asyncio.run(admin.providers_overview()), force))
            case ("GET", ["spend"]):
                self.server.refresh_jobs()
                self._json(admin.spend(min(max(_number(query.get("days"), 30), 1), 366)))
            case ("GET", ["credits"]):
                self._json(cache.get("credits", SLOW_CACHE_SECONDS, lambda: asyncio.run(admin.credits()), force))
            case ("GET", ["prices"]):
                catalog = cache.get("catalog", SLOW_CACHE_SECONDS, lambda: asyncio.run(admin.offer_catalog()), force)
                count = query.get("count")
                self._json(
                    admin.compare_prices(
                        catalog,
                        gpu=query.get("gpu") or None,
                        gpu_count=int(_number(count, 0)) or None,
                        cpu=_number(query.get("cpu"), 0) or None,
                        memory=_number(query.get("memory"), 0) or None,
                        hours=_number(query.get("hours"), 1),
                        include_unavailable=query.get("all") == "1",
                    )
                )
            case ("GET", ["volumes"]):
                self._json(cache.get("volumes", SLOW_CACHE_SECONDS, admin.volumes_overview, force))
            case ("GET", ["config"]):
                self._json(admin.config_dict())
            case _:
                self._error(HTTPStatus.NOT_FOUND, "no such endpoint")


def _number(value: str | None, default: float) -> float:
    """A query parameter as a finite number; ``ValueError`` (a 400) if it is not one."""
    if value is None or value == "":
        return default
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"not a finite number: {value!r}")
    return number


def make_server(host: str = "127.0.0.1", port: int = 8765, token: str | None = None) -> DashboardServer:
    return DashboardServer((host, port), token or secrets.token_urlsafe(24))


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """Run the dashboard until interrupted."""
    try:
        server = make_server(host, port)
    except OSError as exc:
        if port != 0:
            log.warning("Port %s is taken (%s); using a free one", port, exc)
            server = make_server(host, 0)
        else:
            raise
    print(f"neocompute dashboard: {server.url}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(server.url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

"""Web endpoints: a job that serves HTTP at a public address.

::

    @app.web_server(8000, timeout=4 * 3600)
    def ui():
        subprocess.Popen(["python", "-m", "http.server", "8000"])

    @app.asgi_app(timeout=3600)
    def api():
        from fastapi import FastAPI
        web = FastAPI()
        ...
        return web

    call = ui.spawn()
    print(call.get_web_url())   # https://<random>.trycloudflare.com
    call.cancel()               # when done

Or from the shell: ``ncpt serve app.py::ui``. The job runs until it is
cancelled or reaches its ``timeout``; there is no scaling to zero between
requests, so you pay for the time it is up. The address comes from a
Cloudflare quick tunnel (see ``neocompute.runtime.tunnel``) and changes on
every start. Once deployed (``ncpt deploy``), ``Function.from_name(...).get_web_url()``
returns the latest address.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from neocompute.api.function import Function
from neocompute.config import get_config
from neocompute.engine.jobcontext import home_storage
from neocompute.runtime import web as runtime

if TYPE_CHECKING:
    from neocompute.api.app import App


class WebFunction(Function[..., Any]):
    """A web endpoint. ``spawn()`` starts it; ``FunctionCall.get_web_url()`` gives its address."""

    def _target(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, tuple[Any, ...], dict[str, Any]]:
        if args or kwargs:
            raise TypeError("A web endpoint takes no arguments")
        kind, port, startup = self.web["kind"], self.web["port"], self.web["startup_timeout"]
        return runtime.serve, (kind, self._fn, port, startup), {}

    def get_web_url(self) -> str | None:
        """The latest address this endpoint published (from any process), or ``None``."""
        try:
            data = home_storage(get_config()).fs.cat_file(home_storage(get_config())._path(f"web/{self.tag}.json"))
        except FileNotFoundError:
            return None
        return str(json.loads(data)["url"])


def web_function(app: App, fn: Callable[..., Any], *, kind: str, port: int, startup_timeout: float, options: dict[str, Any]) -> WebFunction:
    from neocompute.api.app import App as BaseApp

    function = BaseApp.function(app, **options)(fn)  # the base method: a subclass may route web functions here
    web = WebFunction.__new__(WebFunction)
    web.__setstate__(function.__getstate__())
    web.web = {"kind": kind, "port": port, "startup_timeout": startup_timeout}
    if kind == "asgi" and not any(p.split("[")[0].split("=")[0].strip().lower() == "uvicorn" for p in web.image.spec.pip_packages):
        web.image = web.image.pip_install("uvicorn")
    app.functions[web._name] = web
    return web

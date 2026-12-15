"""Deployed apps: function definitions published to the home, callable from anywhere.

``ncpt deploy app.py`` (or ``app.deploy()``) pickles each function and class
of the app into ``deployments/<app>/`` in the home. Then, on any machine set
up with the same home::

    embed = nc.Function.from_name("search", "embed")
    embed.remote("hello")

There is no server: the caller submits the job itself, as it would for a
function it defined. That means:

* the caller needs the Python minor version the app was deployed with
  (functions are pickled by value), and the packages the function's arguments and
  results need;
* secrets must be ``nc.Secret.from_name``: only their names are published, and
  each caller looks them up on its own machine (``ncpt secret create``);
* deploying also starts what should be running: ``min_containers`` warm
  containers and web endpoints (the previous deployment's are stopped),
  and records schedules for ``ncpt schedule``.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from neocompute._sync import run_sync
from neocompute.config import get_config
from neocompute.core.workload import host_python_version
from neocompute.engine.jobcontext import home_storage
from neocompute.errors import ConfigError, JobNotFoundError
from neocompute.runtime import serialization

if TYPE_CHECKING:
    from neocompute.api.app import App
    from neocompute.api.cls import Cls
    from neocompute.api.function import Function

log = logging.getLogger("neocompute")

PREFIX = "deployments"


class NotFoundError(JobNotFoundError):
    """No deployed function or class by that name."""


def _check_secrets(owner: str, secrets: list[Any]) -> None:
    inline = [s for s in secrets if s.name is None]
    if inline:
        raise ConfigError(
            f"{owner} has secrets given by value ({', '.join(repr(s) for s in inline)}). A deployment publishes "
            "definitions to the home, so it takes only named secrets: store them with `ncpt secret create NAME KEY=VALUE` "
            "and use nc.Secret.from_name(NAME)."
        )


def _manifest(app_name: str) -> dict[str, Any]:
    home = home_storage(get_config())
    try:
        return json.loads(run_sync(home.get(f"{PREFIX}/{app_name}/_app.json")))
    except FileNotFoundError:
        return {}


def deploy_app(app: App, *, name: str | None = None) -> list[str]:
    """Publish ``app``; returns what was deployed. See the module docs."""
    from neocompute.api.web import WebFunction
    from neocompute.engine.call import FunctionCall

    app_name = name or app.name
    home = home_storage(get_config())
    for function in app.functions.values():
        _check_secrets(function.tag, function.secrets)
    for cls in app.classes.values():
        _check_secrets(cls.tag, cls._template.secrets)
    previous = _manifest(app_name)
    now = datetime.now(timezone.utc).isoformat()
    entries: dict[str, Any] = {}
    for key, function in app.functions.items():
        data = serialization.dumps_with_code(function, [function._fn])
        run_sync(home.put(f"{PREFIX}/{app_name}/functions/{key}.pkl", data))
        schedule = getattr(function, "schedule", None)
        entries[key] = {
            "kind": "web" if isinstance(function, WebFunction) else "function",
            "schedule": repr(schedule) if schedule is not None else None,
            "pool": function.pool is not None,
        }
    for key, cls in app.classes.items():
        run_sync(home.put(f"{PREFIX}/{app_name}/classes/{key}.pkl", serialization.dumps_with_code(cls, [cls._user_cls])))
        entries[key] = {"kind": "class", "methods": list(cls._methods), "pool": cls._template.pool is not None}
    manifest = {
        "app": app_name,
        "deployed_at": now,
        "python": host_python_version(),
        "entries": entries,
        "web_calls": {},
        "schedule_since": {k: previous.get("schedule_since", {}).get(k, now) for k, e in entries.items() if e.get("schedule")},
    }
    for key, call_id in previous.get("web_calls", {}).items():  # the old endpoint makes way for the new one
        try:
            FunctionCall.from_id(call_id).cancel()
        except (JobNotFoundError, Exception) as exc:
            log.info("Could not stop the previous %s endpoint (%s): %s", key, call_id, exc)
    for key, function in app.functions.items():
        if isinstance(function, WebFunction):
            manifest["web_calls"][key] = function.spawn().call_id
        elif function.pool is not None and function.pool.min_containers:
            function.keep_warm(function.pool.min_containers)
    run_sync(home.put(f"{PREFIX}/{app_name}/_app.json", json.dumps(manifest, indent=2).encode()))
    return sorted(entries)


def _load(app_name: str, kind: str, name: str) -> Any:
    manifest = _manifest(app_name)
    if not manifest:
        raise NotFoundError(f"No app {app_name!r} is deployed in this home")
    if manifest["python"] != host_python_version():
        raise ConfigError(f"App {app_name!r} was deployed with Python {manifest['python']}; this is {host_python_version()}")
    home = home_storage(get_config())
    try:
        data = run_sync(home.get(f"{PREFIX}/{app_name}/{kind}/{name}.pkl"))
    except FileNotFoundError:
        names = sorted(k for k, e in manifest["entries"].items() if (e["kind"] == "class") == (kind == "classes"))
        raise NotFoundError(f"App {app_name!r} has no {kind[:-2] if kind == 'classes' else 'function'} {name!r}; it has: {', '.join(names) or 'none'}") from None
    return serialization.loads(data)


def function_from_name(app_name: str, name: str) -> Function[..., Any]:
    return _load(app_name, "functions", name)  # type: ignore[no-any-return]


def cls_from_name(app_name: str, name: str) -> Cls:
    return _load(app_name, "classes", name)  # type: ignore[no-any-return]


def list_deployments() -> list[dict[str, Any]]:
    home = home_storage(get_config())
    found = []
    for key in run_sync(home.list(PREFIX)):
        if key.endswith("/_app.json"):
            try:
                found.append(json.loads(run_sync(home.get(key))))
            except (FileNotFoundError, ValueError):
                continue
    return found


def update_manifest(app_name: str, **changes: Any) -> None:
    manifest = _manifest(app_name)
    manifest.update(changes)
    run_sync(home_storage(get_config()).put(f"{PREFIX}/{app_name}/_app.json", json.dumps(manifest, indent=2).encode()))


def stop_app(app_name: str) -> None:
    """Stop the deployment's endpoints and warm containers, and delete its definitions."""
    from neocompute.engine.call import FunctionCall

    manifest = _manifest(app_name)
    if not manifest:
        raise NotFoundError(f"No app {app_name!r} is deployed in this home")
    for call_id in manifest.get("web_calls", {}).values():
        try:
            FunctionCall.from_id(call_id).cancel()
        except Exception as exc:
            log.info("Could not stop %s: %s", call_id, exc)
    for key, entry in manifest.get("entries", {}).items():
        if entry.get("pool") and entry["kind"] == "function":
            try:
                function_from_name(app_name, key).stop_containers()
            except Exception as exc:
                log.info("Could not stop the containers of %s: %s", key, exc)
    run_sync(home_storage(get_config()).delete_prefix(f"{PREFIX}/{app_name}"))

"""Loading a user's file and calling things in it from the command line."""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import re
import runpy
import sys
import types
from pathlib import Path
from typing import Any

from neocompute.errors import ConfigError


def split_target(target: str) -> tuple[Path, str | None]:
    """``app.py::Model.generate`` -> (``app.py``, ``"Model.generate"``)."""
    path, sep, name = target.partition("::")
    return Path(path), (name or None) if sep else None


def load_module(path: Path) -> types.ModuleType:
    """Import ``path`` as a module (not as ``__main__``), so its main block doesn't run."""
    path = path.expanduser().resolve()
    if not path.is_file():
        raise ConfigError(f"No such file: {path}")
    name = re.sub(r"\W", "_", path.stem)
    if name in sys.modules and getattr(sys.modules[name], "__file__", None) != str(path):
        name = f"_ncpt_{name}"
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def apps_in(namespace: dict[str, Any]) -> list[Any]:
    from neocompute.api.app import App

    seen: list[Any] = []
    for value in namespace.values():
        if isinstance(value, App) and value not in seen:
            seen.append(value)
    return seen


def find(module: types.ModuleType, name: str) -> Any:
    obj: Any = module
    for part in name.split("."):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            raise ConfigError(f"{module.__file__} has no {name!r}") from None
    return obj


def _signature_of(obj: Any) -> inspect.Signature:
    from neocompute.api.function import Function

    fn = obj.get_raw_f() if isinstance(obj, Function) else getattr(obj, "__wrapped__", obj)
    signature = inspect.signature(fn)
    params = [p for p in signature.parameters.values() if p.name != "self"]
    return signature.replace(parameters=params)


def _converter(annotation: Any) -> Any:
    if isinstance(annotation, str):
        return {"int": int, "float": float, "str": str, "bool": bool}.get(annotation, str)
    return annotation if annotation in (int, float, str, bool) else str


def parse_args(obj: Any, argv: list[str], prog: str) -> dict[str, Any]:
    """Keyword arguments for ``obj`` from ``--name value`` options, typed by its annotations."""
    parser = argparse.ArgumentParser(prog=prog, description=(inspect.getdoc(obj) or "").split("\n")[0] or None)
    for p in _signature_of(obj).parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        kind = _converter(p.annotation)
        flag = "--" + p.name.replace("_", "-")
        if kind is bool:
            parser.add_argument(flag, dest=p.name, action=argparse.BooleanOptionalAction, default=None if p.default is p.empty else p.default, required=p.default is p.empty)
        else:
            parser.add_argument(flag, dest=p.name, type=kind, required=p.default is p.empty, default=None if p.default is p.empty else p.default)
    return vars(parser.parse_args(argv))


def run_target(target: str, argv: list[str]) -> Any:
    """``ncpt run file.py::name --arg x``: a function runs remotely, an entrypoint or plain function here."""
    from neocompute.api.function import Function
    from neocompute.api.web import WebFunction
    from neocompute.engine.output import enable_output

    path, name = split_target(target)
    assert name is not None
    module = load_module(path)
    obj = find(module, name)
    kwargs = parse_args(obj, argv, prog=f"ncpt run {target}")
    if isinstance(obj, WebFunction):
        return serve(obj)
    with enable_output():
        if isinstance(obj, Function):
            if obj.is_generator:
                for item in obj.remote_gen(**kwargs):
                    print(repr(item), flush=True)
                return None
            return obj.remote(**kwargs)
        if callable(obj):
            return obj(**kwargs)
    raise ConfigError(f"{name} is not callable")


def run_script(path: Path, argv: list[str]) -> None:
    """``ncpt run file.py``: run it as a script; then, if it has a local entrypoint it didn't call, call that."""
    from neocompute.engine.output import enable_output

    sys.argv = [str(path), *argv]
    sys.path.insert(0, str(path.resolve().parent))
    with enable_output():
        namespace = runpy.run_path(str(path), run_name="__main__")
        waiting = [
            (key, fn)
            for app in apps_in(namespace)
            for key, fn in app.local_entrypoints.items()
            if fn.__neocompute_calls__["count"] == 0
        ]
        if len(waiting) > 1:
            raise ConfigError(f"{path} has several local entrypoints; pick one: " + ", ".join(f"{path}::{k}" for k, _ in waiting))
        if waiting:
            key, fn = waiting[0]
            fn(**parse_args(fn, argv, prog=f"ncpt run {path}"))


def serve(function: Any) -> None:
    """Start a web endpoint, print its address, and stop it on Ctrl+C."""
    from neocompute.cli.ui import console

    call = function.spawn()
    try:
        with console.status(f"Starting {function.tag} ({call.call_id})..."):
            url = call.get_web_url(timeout=function.web["startup_timeout"] + 600)
        console.print(f"[green]Serving[/] {function.tag} at [bold]{url}[/]")
        console.print("[dim]Ctrl+C stops it.[/]")
        call.get()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            call.cancel()
        except Exception:
            pass

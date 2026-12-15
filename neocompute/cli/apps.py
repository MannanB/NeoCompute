"""Commands for apps: deploy, serve, secrets and schedules."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import typer
from rich.markup import escape
from rich.table import Table

from neocompute.cli.ui import _ago, _fail, _print_json, console
from neocompute.errors import ComputeError

app = typer.Typer()
secret_app = typer.Typer(help="Named secrets on this machine, for secrets=[nc.Secret.from_name(...)].", no_args_is_help=True)
schedule_app = typer.Typer(help="Run deployed functions on their schedules.", no_args_is_help=True)
apps_app = typer.Typer(help="Apps deployed to your home.", invoke_without_command=True)


@app.command()
def deploy(
    file: Path = typer.Argument(..., help="The Python file that defines the app."),
    name: Optional[str] = typer.Option(None, "--name", help="Deploy under this name instead of the app's."),
    only: Optional[str] = typer.Option(None, "--app", help="When the file has several apps: deploy only this one."),
) -> None:
    """Publish an app's functions to your home, so any machine can call them (Function.from_name)."""
    from neocompute.cli.loader import apps_in, load_module

    try:
        module = load_module(file)
        apps = [a for a in apps_in(vars(module)) if only is None or a.name == only]
        if not apps:
            _fail(f"{file} defines no nc.App" + (f" named {only!r}" if only else ""))
        for found in apps:
            with console.status(f"Deploying {found.name}..."):
                entries = found.deploy(name=name)
            console.print(f"[green]Deployed[/] [bold]{escape(name or found.name)}[/]: {', '.join(entries)}")
            console.print(f'[dim]Call it from anywhere with your home: nc.Function.from_name("{escape(name or found.name)}", "{entries[0]}")[/]')
    except (ComputeError, OSError) as exc:
        _fail(str(exc))


@app.command()
def serve(target: str = typer.Argument(..., help="file.py::endpoint, or file.py if it has one web endpoint.")) -> None:
    """Start a web endpoint (@app.web_server / @app.asgi_app), print its address, stop it on Ctrl+C."""
    from neocompute.api.web import WebFunction
    from neocompute.cli.loader import apps_in, find, load_module, serve as serve_function, split_target

    path, name = split_target(target)
    try:
        module = load_module(path)
        if name is None:
            endpoints = [f for a in apps_in(vars(module)) for f in a.functions.values() if isinstance(f, WebFunction)]
            if len(endpoints) != 1:
                _fail(f"{path} has {len(endpoints)} web endpoints; name one: {path}::NAME")
            function = endpoints[0]
        else:
            function = find(module, name)
            if not isinstance(function, WebFunction):
                _fail(f"{name} is not a web endpoint (@app.web_server or @app.asgi_app)")
        serve_function(function)
    except (ComputeError, OSError) as exc:
        _fail(str(exc))


@apps_app.callback()
def apps_list(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    """List deployed apps."""
    if ctx.invoked_subcommand is not None:
        return
    from neocompute.api.deploy import list_deployments

    rows = list_deployments()
    if as_json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]Nothing deployed yet: ncpt deploy app.py[/]")
        return
    table = Table(box=None, header_style="bold dim")
    for column in ("APP", "FUNCTIONS", "PYTHON", "DEPLOYED"):
        table.add_column(column)
    for row in rows:
        table.add_row(row["app"], ", ".join(row["entries"]), row["python"], _ago(row["deployed_at"]))
    console.print(table)


@apps_app.command("stop")
def apps_stop(name: str) -> None:
    """Stop a deployed app's endpoints and warm containers, and remove it."""
    from neocompute.api.deploy import stop_app

    try:
        stop_app(name)
    except ComputeError as exc:
        _fail(str(exc))
    console.print(f"Stopped and removed {name}.")


# Secrets


@secret_app.command("create")
def secret_create(
    name: str,
    values: Optional[list[str]] = typer.Argument(None, help="KEY=VALUE, or KEY to take the value from your environment."),
    from_dotenv: Optional[Path] = typer.Option(None, "--from-dotenv", help="Read KEY=VALUE lines from this file."),
    force: bool = typer.Option(False, "--force", help="Replace a secret with this name."),
) -> None:
    """Store a named secret on this machine (readable only by you)."""
    from neocompute.api.secret import Secret, parse_dotenv

    found: dict[str, str] = {}
    if from_dotenv is not None:
        found.update(parse_dotenv(from_dotenv.read_text(encoding="utf-8")))
    for item in values or []:
        key, sep, value = item.partition("=")
        if not sep:
            if key not in os.environ:
                _fail(f"{key} is not set in your environment; write {key}=VALUE")
            value = os.environ[key]
        found[key] = value
    if not found:
        _fail("give KEY=VALUE pairs or --from-dotenv")
    try:
        Secret.create(name, found, overwrite=force)
    except (ComputeError, ValueError) as exc:
        _fail(str(exc))
    console.print(f"Stored secret [bold]{escape(name)}[/] with {', '.join(sorted(found))}.")


@secret_app.command("list")
def secret_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """Named secrets and their keys (never the values)."""
    from neocompute.api.secret import Secret

    rows = Secret.list()
    if as_json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]No secrets yet: ncpt secret create NAME KEY=VALUE[/]")
    for name, keys in rows.items():
        console.print(f"{escape(name)}  [dim]{', '.join(keys)}[/]")


@secret_app.command("delete")
def secret_delete(name: str) -> None:
    """Delete a named secret."""
    from neocompute.api.secret import Secret

    if not Secret.delete(name):
        _fail(f"no secret {name!r}")
    console.print(f"Deleted {name}.")


# Schedules


@schedule_app.command("list")
def schedule_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """Scheduled functions of deployed apps, and when they run next."""
    from neocompute.admin.schedules import schedules

    rows = schedules()
    if as_json:
        _print_json([{**r.__dict__, "last": r.last.isoformat(), "next": r.next.isoformat()} for r in rows])
        return
    if not rows:
        console.print("[dim]No scheduled functions deployed.[/]")
        return
    table = Table(box=None, header_style="bold dim")
    for column in ("FUNCTION", "SCHEDULE", "LAST", "NEXT (UTC)"):
        table.add_column(column)
    for r in rows:
        table.add_row(f"{r.app}.{r.function}", r.schedule, _ago(r.last.isoformat()), f"{r.next:%Y-%m-%d %H:%M}")
    console.print(table)


@schedule_app.command("tick")
def schedule_tick() -> None:
    """Start whatever is due now. Meant to be run every minute (ncpt schedule install)."""
    from neocompute.admin.schedules import tick

    for name, call_id in tick():
        console.print(f"started {name}: {call_id}")


@schedule_app.command("run")
def schedule_run(
    interval: float = typer.Option(30.0, help="Seconds between checks."),
    detach: bool = typer.Option(False, "--detach", "-d", help="Run it on a machine that stays on (see ncpt run --detach)."),
    on: Optional[str] = typer.Option(None, "--on", help="With --detach: where, e.g. ssh."),
    timeout: str = typer.Option("24h", "--timeout", help="With --detach: how long it keeps running."),
) -> None:
    """Keep running schedules until stopped (here, or detached)."""
    if not detach:
        from neocompute.admin.schedules import run_forever

        run_forever(interval)
        return
    import tempfile

    from neocompute.cli.jobs import run as run_command

    folder = Path(tempfile.mkdtemp(prefix="ncpt-schedule-"))
    script = folder / "ncpt_schedules.py"
    script.write_text(f"from neocompute.admin.schedules import run_forever\n\nrun_forever({interval!r})\n", encoding="utf-8")
    cwd = os.getcwd()
    os.chdir(folder)
    try:
        run_command(script=script.name, args=None, detach=True, on=on, timeout=timeout, with_=None, env=None, providers=None)
    finally:
        os.chdir(cwd)


@schedule_app.command("install")
def schedule_install(print_only: bool = typer.Option(False, "--print", help="Only print the crontab line.")) -> None:
    """Tick every minute from your crontab, on this machine."""
    from neocompute.admin.schedules import cron_line, install_cron

    if print_only:
        console.print(cron_line(), highlight=False, soft_wrap=True)
        return
    try:
        line = install_cron()
    except (OSError, Exception) as exc:
        _fail(f"could not edit your crontab: {exc}\nAdd this line yourself:\n{cron_line()}")
    console.print(f"Added to your crontab:\n[dim]{escape(line)}[/]")


@schedule_app.command("uninstall")
def schedule_uninstall() -> None:
    """Remove the line ncpt schedule install added."""
    from neocompute.admin.schedules import uninstall_cron

    console.print("Removed." if uninstall_cron() else "It was not installed.")

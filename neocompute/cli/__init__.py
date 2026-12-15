"""Command line: ``ncpt`` (or ``python -m neocompute``).

Runs in its own process, so it reads configuration from the config file
(``~/.neocompute/config.toml``) and ``NEOCOMPUTE_*`` environment variables.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

import typer

from neocompute import __version__
from neocompute.cli import apps, jobs, prices, setup, spend, volumes
from neocompute.cli.ui import _banner, console, err
from neocompute.config import configure
from neocompute.errors import ComputeError

app = typer.Typer(
    name="ncpt",
    help="Run Python on any GPU provider: jobs, spending, prices and setup.",
    invoke_without_command=True,
    add_completion=False,
    rich_markup_mode="rich",
)


@app.callback()
def _main(
    ctx: typer.Context,
    state_dir: Optional[Path] = typer.Option(None, "--state-dir", help="State directory (default ~/.neocompute)."),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help="Default provider for this command."),
) -> None:
    overrides: dict[str, Any] = {}
    if state_dir is not None:
        overrides["state_dir"] = state_dir
    if provider is not None:
        overrides["provider"] = provider
    if overrides:
        configure(**overrides)
    if ctx.invoked_subcommand is None:
        _banner()
        console.print(ctx.get_help())
        raise typer.Exit()


@app.command()
def version() -> None:
    """Show the neocompute version."""
    if console.is_terminal:
        _banner()
    else:
        console.print(f"neocompute {__version__}")


@app.command()
def dashboard(
    host: str = typer.Option("127.0.0.1", help="Address to listen on. Keep the default unless you know why."),
    port: int = typer.Option(8765, help="Port; 0 picks a free one."),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open it in the browser."),
) -> None:
    """Open the dashboard: jobs, spending, prices, providers and volumes in the browser."""
    from neocompute.dashboard import serve

    _banner()
    serve(host=host, port=port, open_browser=open_browser)


for module in (jobs, apps, spend, prices, setup):
    app.registered_commands += module.app.registered_commands
app.add_typer(volumes.app, name="volumes")
app.add_typer(apps.apps_app, name="apps")
app.add_typer(apps.secret_app, name="secret")
app.add_typer(apps.schedule_app, name="schedule")
app.add_typer(setup.config_app, name="config")


def main() -> None:
    try:
        app()
    except ComputeError as exc:
        err.print(f"[red]error:[/] {exc}")
        sys.exit(1)

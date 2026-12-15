"""Commands that set neocompute up: init, login, home, providers, config."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import typer
from rich.markup import escape
from rich.table import Table

from neocompute import admin
from neocompute import credentials as lg
from neocompute.cli.ui import BRAND, _banner, _fail, _print_json, _run, console
from neocompute.config import config_path, configure
from neocompute.errors import ComputeError
from neocompute.providers import provider_availability

app = typer.Typer()
config_app = typer.Typer(help="Show or create the configuration file.", no_args_is_help=True)

_TEMPLATE = """\
# neocompute configuration. Keys match neocompute.Config; NEOCOMPUTE_* environment
# variables and configure(...) calls take precedence.

provider = "auto"          # or "local", "ssh", "modal", "runpod", ...
free_only = true           # never spend money
# home = "s3://my-bucket/neocompute"    # REQUIRED for remote providers: holds writable volumes, checkpoints
#                                        # and job files (or gs://..., hf://buckets/me/neocompute). `ncpt home <url>`
# volumes_on = "modal"                   # keep writable volumes in a provider's storage instead (or a URL)
# auto_providers = ["local", "modal"]    # default: every provider you're logged in to
# max_attempts = 3                       # failover after infrastructure failures
# spot = true                            # let every function use spot machines ("only": never pay for on-demand);
#                                        # or per function: @app.function(spot=True)

# [providers.ssh]                        # a machine of your own; or `ncpt login ssh`
# host = "me@gpu-box"
# max_concurrency = 1

# [providers.modal]
# monthly_credits_usd = 30

# [providers.lightning]
# monthly_credits_usd = 15

# [providers.gcp]                        # spends trial credit only; copy it from Billing > Credits
# project = "my-project"
# credit_usd = 300
# credit_as_of = "2026-12-01"
# credit_expires = "2027-03-01"

# [providers.runpod]                     # paid GPU pods; `ncpt login runpod`; needs free_only = false
# clouds = ["secure"]                    # add "community" for cheaper pods on hosts' own machines
# volume_datacenter = "US-KS-2"          # keep datasets and models on a network volume there (secure only)

# [providers.vast]                       # paid GPU market; `ncpt login vast`; needs free_only = false
# clouds = ["secure"]                    # add "community" for verified hosts outside datacenters
# min_reliability = 0.95
# volume_gb = 50                         # keep datasets and models on a volume; pins jobs to its machine
"""


@app.command()
def init() -> None:
    """Get started: write a config file if there is none, then show what to log in to."""
    _banner()
    path = config_path()
    if path.exists():
        console.print(f"Config: {escape(str(path))} [dim](already there, left as is)[/]", soft_wrap=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_TEMPLATE, encoding="utf-8")
        console.print(f"Config: wrote {escape(str(path))}", soft_wrap=True)
    console.print()
    login(provider=None, force=False)
    console.print()
    console.print(f"[bold {BRAND}]Next[/]")
    for command, what in (
        ("ncpt home s3://bucket/nc", "set your home (s3://, gs://, hf://buckets/): remote providers need one"),
        ("ncpt login modal", "log in to a provider (any name from the list above)"),
        ("ncpt prices T4", "compare what a GPU costs on every provider you have"),
        ("ncpt dashboard", "watch jobs, spending and prices in the browser"),
    ):
        console.print(f"  [{BRAND}]{command:<26}[/] [dim]{what}[/]")


@app.command()
def login(
    provider: Optional[str] = typer.Argument(None, help="Provider to log in to; omit to see every provider's status."),
    force: bool = typer.Option(False, "--force", "-f", help="Replace existing credentials without asking."),
) -> None:
    """Save a provider's credentials (asks for the token or key to paste)."""
    methods = lg.login_methods()
    if provider is None:
        table = Table(box=None, header_style="bold dim")
        for column in ("PROVIDER", "LOGGED IN", "HOW"):
            table.add_column(column, no_wrap=column != "HOW", overflow="fold")
        for name, method in methods.items():
            found = lg.logged_in(name)
            how = method.command or f"ncpt login {name}"
            table.add_row(name, f"[green]{escape(found)}[/]" if found else "[dim]no[/]", f"[dim]{escape(how)}[/]")
        console.print(table)
        return
    if provider not in methods:
        _fail(f"Unknown provider {provider!r}; expected one of: {', '.join(methods)}")
    method = methods[provider]
    found = lg.logged_in(provider)
    if method.instructions:
        console.print(escape(method.instructions))
        if found:
            console.print(f"[dim]Found existing credentials: {escape(found)}.[/]")
        return
    if found and not force and not typer.confirm(f"{provider} credentials already exist ({found}). Replace them?"):
        raise typer.Exit(1)
    if method.url:
        console.print(f"Get one at {escape(method.url)}")
    values = {
        f.name: typer.prompt(f.prompt, hide_input=f.secret, **({"default": "", "show_default": False} if f.optional else {}))
        for f in method.fields
    }
    try:
        result = lg.login(provider, **values)
    except (ValueError, TypeError, ComputeError) as exc:
        _fail(str(exc))
    console.print(f"[green]{escape(result.message)}[/]" + (f" [dim]({escape(result.saved_to)})[/]" if result.saved_to else ""))
    reason = provider_availability(provider)
    if reason:
        console.print(f"[yellow]{provider} is not usable yet:[/] {escape(reason)}")


@app.command()
def home(
    url: str = typer.Argument(None, help="Set the home to this URL: s3://bucket/prefix, gs://bucket/prefix, hf://buckets/me/name or modal://volume."),
    check: bool = typer.Option(True, "--check/--no-check", help="Write and read back a test file."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show or set your home: the bucket that holds writable volumes, checkpoints and job files.

    Every remote provider needs a home its jobs can reach. Without one, only
    local jobs run, and their home is a directory in ~/.neocompute.
    """
    if url:
        path = admin.set_home(url)
        configure(home=url if "://" in url else str(Path(url).expanduser().absolute()))
        if not as_json:
            console.print(f"Home: wrote {escape(url)} to {escape(str(path))}", soft_wrap=True)
    data = _run(admin.home_status(probe=check))
    if as_json:
        _print_json(data)
        return
    where = data["url"] + ("" if data["configured"] else " [dim](not set: local jobs only)[/]")
    console.print(f"[bold]Home[/]  {where}", soft_wrap=True)
    if data["writable"] is True:
        console.print("  [green]✓[/] writable from this machine")
    elif data["writable"] is False:
        console.print(f"  [red]✗[/] not writable from this machine: {escape(str(data['error']))}", soft_wrap=True)
    table = Table(box=None, header_style="bold dim")
    table.add_column("PROVIDER", no_wrap=True)
    table.add_column("JOBS REACH THE HOME", overflow="fold")
    for p in data["providers"]:
        if p.get("reaches_home") and not p["reason"]:
            reach = "[green]yes[/]"
        elif "reaches_home" not in p:
            reach = f"[dim]– {escape(str(p['reason']))}[/]"
        else:
            reach = f"[yellow]no[/] [dim]{escape(str(p['reason']))}[/]"
        table.add_row(p["name"], reach)
    console.print()
    console.print(table)
    if data["writable"] is False:
        raise typer.Exit(1)


@app.command()
def providers(
    offers: bool = typer.Option(False, "--offers", help="Also list each provider's offers (may call provider APIs)."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show providers, whether they are usable here, and why not."""
    rows = _run(admin.providers_overview(with_offers=offers))
    if as_json:
        _print_json(rows)
        return
    table = Table(box=None, header_style="bold dim")
    for column in ("PROVIDER", "STATUS", "GPU"):
        table.add_column(column, no_wrap=True)
    table.add_column("DETAILS", overflow="fold")

    def mark(value: Any) -> str:
        return "[green]yes[/]" if value else "[dim]no[/]"

    for p in rows:
        caps = p["capabilities"] or {}
        name = p["name"] + (" [dim](default)[/]" if p["default"] else "")
        if not p["available"]:
            table.add_row(name, "[yellow]unavailable[/]", "", f"[dim]{escape(str(p['reason']))}[/]")
        elif p.get("home_problem"):
            table.add_row(name, "[yellow]no home[/]", mark(caps.get("gpu")), f"[dim]{escape(p['home_problem'])}[/]")
        else:
            details = caps.get("notes", [])
            table.add_row(name, "[green]ready[/]", mark(caps.get("gpu")), "[dim]" + escape("; ".join(details)) + "[/]")
    console.print(table)
    if offers:
        for p in rows:
            for o in p["offers"]:
                price = "unknown" if o["price_per_hour"] is None else f"${o['price_per_hour']:.3f}/h"
                gpu = f"{o['gpu']['count']}x {o['gpu']['type']}" if o.get("gpu") else "cpu"
                console.print(f"  {p['name']}/{o['name']}: {gpu}, {price}")


@config_app.command("show")
def config_show() -> None:
    """Print the effective configuration (credentials masked)."""
    _print_json(admin.config_dict())


@config_app.command("path")
def config_path_cmd() -> None:
    """Print where the config file is read from."""
    path = config_path()
    console.print(f"{path}{'' if path.exists() else ' [dim](does not exist)[/]'}")


@config_app.command("init")
def config_init(force: bool = typer.Option(False, help="Overwrite an existing file.")) -> None:
    """Write a commented config file to start from."""
    path = config_path()
    if path.exists() and not force:
        _fail(f"{path} exists; use --force to overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_TEMPLATE, encoding="utf-8")
    console.print(f"Wrote {path}")

"""Command line: ``neocompute`` (also installed as ``nc`` and ``ncpt``).

Runs in its own process, so it reads configuration from the config file
(``~/.neocompute/config.toml``) and ``NEOCOMPUTE_*`` environment variables.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from neocompute import __version__, admin
from neocompute.config import config_path, configure, get_config
from neocompute.errors import ComputeError, JobNotFoundError

app = typer.Typer(
    name="neocompute",
    help="Manage jobs, quotas, volumes and the dashboard.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)
volumes_app = typer.Typer(help="Writable volumes in your home storage (or on this machine).", no_args_is_help=True)
config_app = typer.Typer(help="Show or create the configuration file.", no_args_is_help=True)
app.add_typer(volumes_app, name="volumes")
app.add_typer(config_app, name="config")

console = Console()
err = Console(stderr=True)

_STATE_STYLE = {
    "succeeded": "green",
    "failed": "red",
    "cancelled": "yellow",
    "running": "cyan",
    "pending": "blue",
    "submitting": "blue",
}


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _print_json(data: Any) -> None:
    console.print_json(json.dumps(data, default=str))


def _ago(iso: str | None) -> str:
    if not iso:
        return "-"
    delta = datetime.now(timezone.utc) - datetime.fromisoformat(iso)
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def _state(job: dict[str, Any]) -> str:
    state = job["state"]
    label = state if not job.get("failure") or state != "failed" else f"failed ({job['failure']})"
    return f"[{_STATE_STYLE.get(state, 'white')}]{label}[/]"


def _fail(message: str, code: int = 1) -> None:
    err.print(f"[red]error:[/] {message}")
    raise typer.Exit(code)


@app.callback()
def _main(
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


@app.command()
def version() -> None:
    """Show the neocompute version."""
    console.print(f"neocompute {__version__}")


@app.command()
def jobs(
    state: Optional[str] = typer.Option(None, help="Only jobs in this state (pending, running, succeeded, ...)."),
    provider: Optional[str] = typer.Option(None, help="Only jobs on this provider."),
    function: Optional[str] = typer.Option(None, help="Only this function (as 'app.function')."),
    limit: int = typer.Option(25, "--limit", "-n"),
    refresh: bool = typer.Option(True, help="Ask providers about unfinished jobs first."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List recent jobs."""
    if refresh:
        _run(admin.refresh_unfinished())
    rows = admin.list_jobs(state=state, provider=provider, function=function, limit=limit)
    if as_json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]No jobs yet.[/]")
        return
    table = Table(box=None, header_style="bold dim")
    for column in ("JOB", "FUNCTION", "PROVIDER", "STATE", "DURATION", "CREATED"):
        table.add_column(column)
    for job in rows:
        attempt = f" [dim]#{job['attempt']}[/]" if job["attempt"] > 1 else ""
        where = job["provider"] + (f"[dim]/{job['offer']}[/]" if job["offer"] else "")
        table.add_row(job["job_id"] + attempt, job["function"] or "-", where, _state(job), _duration(job["duration_seconds"]), _ago(job["created_at"]))
    console.print(table)


@app.command()
def status(identifier: str = typer.Argument(..., help="A job id or call id."), as_json: bool = typer.Option(False, "--json")) -> None:
    """Show one job, refreshed from its provider, with every attempt of its call."""
    try:
        detail = _run(admin.job_detail(identifier))
    except JobNotFoundError:
        _fail(f"no job or call {identifier!r}")
    if as_json:
        _print_json(detail)
        return
    table = Table.grid(padding=(0, 2))
    table.add_column(style="dim")
    table.add_column()
    for key in ("job_id", "call_id", "function", "provider", "offer", "gpu"):
        if detail.get(key):
            table.add_row(key.replace("_", " "), str(detail[key]))
    table.add_row("state", _state(detail))
    if detail.get("message"):
        table.add_row("message", detail["message"])
    table.add_row("duration", _duration(detail["duration_seconds"]))
    if detail.get("quota"):
        used = detail["consumed"] if detail["consumed"] is not None else detail["reserved"]
        table.add_row("quota", f"{detail['quota']}: {used:.3f}")
    table.add_row("created", f"{detail['created_at']} ({_ago(detail['created_at'])})")
    console.print(table)
    if len(detail["attempts"]) > 1:
        console.print("\n[bold]Attempts[/]")
        for a in detail["attempts"]:
            console.print(f"  #{a['attempt']} {a['job_id']} on {a['provider']}/{a['offer']}: {_state(a)} {a['message'] or ''}")


@app.command()
def logs(
    identifier: str = typer.Argument(..., help="A job id or call id."),
    follow: bool = typer.Option(False, "--follow", "-f", help="Keep printing new output until the job ends."),
) -> None:
    """Print a job's output."""
    try:
        record = admin.find_job(identifier)
    except JobNotFoundError:
        _fail(f"no job or call {identifier!r}")
    shown = 0
    while True:
        text = _run(admin.job_logs(record.job_id))
        sys.stdout.write(text[shown:])
        sys.stdout.flush()
        shown = len(text)
        if not follow:
            return
        record = _run(admin.refresh_job(record))
        if record.state.is_terminal:
            sys.stdout.write(_run(admin.job_logs(record.job_id))[shown:])
            return
        time.sleep(get_config().poll_interval)


@app.command()
def cancel(identifier: str = typer.Argument(..., help="A job id or call id.")) -> None:
    """Cancel a job."""
    try:
        job = _run(admin.cancel_job(identifier))
    except JobNotFoundError:
        _fail(f"no job or call {identifier!r}")
    except ComputeError as exc:
        _fail(str(exc))
    console.print(f"{job['job_id']}: {_state(job)}")


@app.command()
def result(
    identifier: str = typer.Argument(..., help="A job id or call id."),
    timeout: Optional[float] = typer.Option(None, help="Stop waiting after this many seconds."),
) -> None:
    """Wait for a call and print its return value (failing over if needed)."""
    from neocompute.api.function import FunctionCall

    try:
        call = FunctionCall.from_id(identifier)
        value = call.get(timeout=timeout)
    except JobNotFoundError:
        _fail(f"no job or call {identifier!r}")
    except TimeoutError as exc:
        _fail(str(exc), code=2)
    except Exception as exc:
        _fail(f"{type(exc).__name__}: {exc}")
    console.print(repr(value), highlight=True)


@app.command()
def cleanup(
    identifier: Optional[str] = typer.Argument(None, help="Clean only this job (cancelling it if needed)."),
    older_than: float = typer.Option(7.0, help="Clean finished jobs older than this many days."),
    forget: bool = typer.Option(False, help="Also remove them from the job history."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
) -> None:
    """Release provider resources of finished jobs: job files, remote bundles, instances."""
    what = identifier or f"finished jobs older than {older_than:g} days"
    if not yes and not typer.confirm(f"Clean up {what}{' and forget them' if forget else ''}?"):
        raise typer.Exit(1)
    cleaned = _run(admin.cleanup(older_than=timedelta(days=older_than), identifier=identifier, forget=forget))
    console.print(f"Cleaned {len(cleaned)} job(s).")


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
    for column in ("PROVIDER", "STATUS", "GPU", "VOLUMES", "CANCEL"):
        table.add_column(column, no_wrap=True)
    table.add_column("DETAILS", overflow="fold")

    def mark(value: Any) -> str:
        return "[green]yes[/]" if value else "[dim]no[/]"

    for p in rows:
        caps = p["capabilities"] or {}
        name = p["name"] + (" [dim](default)[/]" if p["default"] else "")
        if p["available"]:
            table.add_row(name, "[green]ready[/]", mark(caps.get("gpu")), mark(caps.get("volumes")), mark(caps.get("cancellation")), "[dim]" + "; ".join(caps.get("notes", [])) + "[/]")
        else:
            table.add_row(name, "[yellow]unavailable[/]", "", "", "", f"[dim]{p['reason']}[/]")
    console.print(table)
    if offers:
        for p in rows:
            for o in p["offers"]:
                price = "unknown" if o["price_per_hour"] is None else f"${o['price_per_hour']:.3f}/h"
                gpu = f"{o['gpu']['count']}x {o['gpu']['type']}" if o.get("gpu") else "cpu"
                console.print(f"  {p['name']}/{o['name']}: {gpu}, {price}")


@app.command()
def login(
    provider: Optional[str] = typer.Argument(None, help="Provider to log in to; omit to see every provider's status."),
    force: bool = typer.Option(False, "--force", "-f", help="Replace existing credentials without asking."),
) -> None:
    """Save a provider's credentials (asks for the token or key to paste)."""
    from neocompute import credentials as lg
    from neocompute.providers import provider_availability

    methods = lg.login_methods()
    if provider is None:
        table = Table(box=None, header_style="bold dim")
        for column in ("PROVIDER", "LOGGED IN", "HOW"):
            table.add_column(column, no_wrap=column != "HOW", overflow="fold")
        for name, method in methods.items():
            found = lg.logged_in(name)
            how = method.command or f"nc login {name}"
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
    values = {f.name: typer.prompt(f.prompt, hide_input=f.secret) for f in method.fields}
    try:
        result = lg.login(provider, **values)
    except (ValueError, TypeError, ComputeError) as exc:
        _fail(str(exc))
    console.print(f"[green]{escape(result.message)}[/]" + (f" [dim]({escape(result.saved_to)})[/]" if result.saved_to else ""))
    reason = provider_availability(provider)
    if reason:
        console.print(f"[yellow]{provider} is not usable yet:[/] {escape(reason)}")


@app.command()
def quotas(as_json: bool = typer.Option(False, "--json")) -> None:
    """Show free allowances: used, held by running jobs, and left."""
    rows = _run(admin.quotas_overview())
    if as_json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]No quota-tracked providers are set up.[/]")
        return
    table = Table(box=None, header_style="bold dim")
    for column in ("PROVIDER", "QUOTA", "USED", "HELD", "LEFT", "OF", "RESETS", "SOURCE"):
        table.add_column(column)
    for q in rows:
        unit = "h" if q["unit"] == "gpu_hours" else "$"
        fmt = (lambda v: f"{v:.2f}h") if unit == "h" else (lambda v: f"${v:.2f}")
        table.add_row(q["provider"], q["name"], fmt(q["used"]), fmt(q["reserved"]), fmt(q["remaining"]), fmt(q["limit"]), (q["resets_at"] or "-")[:16], q["source"])
    console.print(table)


@app.command()
def plan(
    gpu: Optional[str] = typer.Option(None, help="GPU count or type, e.g. 1, T4, A100."),
    cpu: Optional[float] = typer.Option(None),
    memory: Optional[float] = typer.Option(None, help="GB."),
    timeout: int = typer.Option(3600, help="Seconds; quotas must cover all of it."),
    provider: Optional[str] = typer.Option(None, help="Plan for one provider instead of 'auto'."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show where a job with these requirements would run, and why not elsewhere."""
    gpu_value: Any = int(gpu) if gpu and gpu.isdigit() else gpu
    data = _run(admin.plan_overview(gpu=gpu_value, cpu=cpu, memory=memory, timeout=timeout, provider=provider))
    if as_json:
        _print_json(data)
        return
    if data["candidates"]:
        console.print("[bold]Candidates[/] (best first)")
        for i, c in enumerate(data["candidates"]):
            cost = "unknown" if c["hourly_cost"] is None else f"${c['hourly_cost']:.3f}/h"
            arrow = "[green]→[/]" if i == 0 else " "
            console.print(f" {arrow} {c['provider']}/{c['offer']}  [dim]{c['tier']}, {cost}[/]")
    else:
        console.print("[yellow]No eligible offer.[/]")
    if data["rejected"] or data["busy"]:
        console.print("\n[bold]Not used[/]")
        for line in data["rejected"]:
            console.print(f"   [dim]{line}[/]")
        for name in data["busy"]:
            console.print(f"   [dim]{name}: at concurrency limit[/]")


@app.command()
def dashboard(
    host: str = typer.Option("127.0.0.1", help="Address to listen on. Keep the default unless you know why."),
    port: int = typer.Option(8765, help="Port; 0 picks a free one."),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open it in the browser."),
) -> None:
    """Open the dashboard: jobs, quotas, providers and volumes in the browser."""
    from neocompute.dashboard import serve

    serve(host=host, port=port, open_browser=open_browser)


# Volumes


@volumes_app.command("list")
def volumes_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """List writable volumes."""
    rows = admin.volumes_overview()
    if as_json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]No volumes yet.[/]")
        return
    table = Table(box=None, header_style="bold dim")
    for column in ("VOLUME", "FILES", "SIZE", "UPDATED"):
        table.add_column(column)
    for v in rows:
        table.add_row(v["name"], str(v["files"]), f"{v['bytes'] / 1e6:.1f} MB", _ago(v["updated_at"]))
    console.print(table)


@volumes_app.command("ls")
def volumes_ls(name: str, path: str = typer.Argument("")) -> None:
    """List the files in a volume."""
    from neocompute.api.volume import Volume

    for item in Volume(name).ls(path):
        console.print(item)


@volumes_app.command("upload")
def volumes_upload(name: str, source: Path = typer.Argument(..., exists=True), path: str = typer.Argument("")) -> None:
    """Add a local file or directory to a volume (at PATH), replacing files with the same names."""
    from neocompute.api.volume import Volume

    console.print(f"{name}: uploaded {Volume(name).upload(source, path)} files")


@volumes_app.command("download")
def volumes_download(name: str, dest: Path, path: str = typer.Argument("")) -> None:
    """Copy a volume (or PATH in it) into a local directory."""
    from neocompute.api.volume import Volume

    console.print(f"{name}: wrote {Volume(name).download(dest, path)} files to {dest}")


@volumes_app.command("rm")
def volumes_rm(name: str, paths: list[str]) -> None:
    """Delete files from a volume."""
    from neocompute.api.volume import Volume

    Volume(name).remove(*paths)


@volumes_app.command("delete")
def volumes_delete(name: str, yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Delete a whole volume and its history."""
    from neocompute.api.volume import Volume

    if not yes and not typer.confirm(f"Delete volume {name!r} and all its history?"):
        raise typer.Exit(1)
    Volume(name).delete()
    console.print(f"Deleted {name}.")


# Config

_TEMPLATE = """\
# neocompute configuration. Keys match neocompute.Config; NEOCOMPUTE_* environment
# variables and configure(...) calls take precedence.

provider = "auto"          # or "local", "kaggle", "modal", ...
free_only = true           # never spend money
# auto_providers = ["local", "kaggle", "modal"]
# home = "hf://buckets/me/neocompute"     # shared writable volumes and checkpoints (or gs://, s3://)
# max_attempts = 3                       # failover after infrastructure failures

# [providers.kaggle]
# gpu_hours_per_week = 30

# [providers.modal]
# monthly_credits_usd = 30

# [providers.lightning]
# monthly_credits_usd = 15

# [providers.gcp]                        # spends trial credit only; copy it from Billing > Credits
# project = "my-project"
# credit_usd = 300
# credit_as_of = "2026-12-01"
# credit_expires = "2027-03-01"

# [providers.colab]                      # paid compute units only; needs the Colab CLI
# runtimes = ["t4", "l4", "a100"]
"""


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
    path.write_text(_TEMPLATE)
    console.print(f"Wrote {path}")


def main() -> None:
    try:
        app()
    except ComputeError as exc:
        err.print(f"[red]error:[/] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()

"""Command line: ``ncpt`` (or ``python -m neocompute``).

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
from rich.console import Console, Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from neocompute import __version__, admin
from neocompute.config import config_path, configure, get_config
from neocompute.errors import ComputeError, JobNotFoundError

app = typer.Typer(
    name="ncpt",
    help="Manage jobs, quotas, volumes and the dashboard.",
    invoke_without_command=True,
    add_completion=False,
    rich_markup_mode="rich",
)
volumes_app = typer.Typer(help="Writable volumes in your home storage (or on this machine).", no_args_is_help=True)
config_app = typer.Typer(help="Show or create the configuration file.", no_args_is_help=True)
app.add_typer(volumes_app, name="volumes")
app.add_typer(config_app, name="config")

console = Console()
err = Console(stderr=True)

BRAND = "#6258e8"
"""The neocompute violet: the C of the mark in ``neocompute.svg``, and the highlight color."""
BRAND_LIGHT = "#9388ff"
"""The lighter tone: the N of the mark."""

_LOGO = """\
     ████     ████████████▀
    █████▄   ████▀▀▀▀▀▀▀▀
   ███▀███▄ ███▀
  ███▀  ███▄██▀
 ▄██▀   ▀████▀█▄▄▄▄▄▄▄▄
▄███     ███▀████████▀"""
_LOGO_TONES = """\
     nnnn     nnncccccccccc
    nnnnnn   nnnccccccccc
   nnnnnnnn nnnn
  nnnn  nnnnnnm
 nnnn   nnnnnmccccccccc
nnnn     nnnmccccccccc"""
"""Per character of ``_LOGO``: ``n`` the N's tone, ``c`` the C's, ``m`` an N pixel above a C pixel."""


def _logo() -> Text:
    tone = {"n": BRAND_LIGHT, "c": BRAND, "m": f"{BRAND_LIGHT} on {BRAND}"}
    logo = Text()
    for chars, tones in zip(_LOGO.splitlines(), _LOGO_TONES.splitlines()):
        for char, key in zip(chars, tones):
            logo.append(char, style=tone.get(key, ""))
        logo.append("\n")
    logo.rstrip()
    return logo


def _banner() -> None:
    """The NC mark and version, on an interactive terminal only (never in piped output)."""
    if not console.is_terminal:
        return
    console.print(_logo(), highlight=False)
    console.print(
        Text.assemble(("Neo", f"bold italic {BRAND_LIGHT}"), ("Compute ", f"bold italic {BRAND}"), (__version__, "dim"), ("  ·  run Python on any GPU, free compute first", "dim"))
    )
    console.print()

_STATE_STYLE: dict[str, str] = {
    "succeeded": "green",
    "failed": "red",
    "cancelled": "yellow",
    "running": "cyan",
    "pending": BRAND,
    "submitting": BRAND,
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


_STATES = ("submitting", "pending", "running", "succeeded", "failed", "cancelled")
_SPARKS = "▁▂▃▄▅▆▇█"


def _money(value: float | None, exact: bool = False) -> str:
    if value is None:
        return "-"
    if value == 0:
        return "$0"
    if value < 0.01:
        return f"${value:.4f}" if exact else "<$0.01"
    if exact and value < 1:
        return f"${value:.3f}"
    return f"${value:,.2f}" if value < 1000 else f"${value:,.0f}"


def _rate(value: float | None) -> str:
    return "unknown" if value is None else "free" if value == 0 else f"{_money(value, exact=True)}/h"


def _hours(value: float | None) -> str:
    if value is None:
        return "-"
    if value >= 10:
        return f"{value:,.0f}h"
    if value >= 1:
        return f"{value:.1f}h"
    if value * 60 >= 1:
        return f"{value * 60:.0f}m"
    return "<1m" if value > 0 else "0h"


def _bar(fraction: float, width: int = 20, style: str = BRAND) -> Text:
    """A horizontal meter: ``fraction`` of ``width`` cells filled."""
    fraction = min(max(fraction, 0.0), 1.0)
    filled = round(fraction * width)
    if fraction > 0 and filled == 0:
        filled = 1
    return Text.assemble(("━" * filled, style), ("─" * (width - filled), "bright_black"))


def _spark(values: list[float]) -> str:
    peak = max(values, default=0)
    if peak <= 0:
        return _SPARKS[0] * len(values)
    return "".join(_SPARKS[0] if v <= 0 else _SPARKS[min(len(_SPARKS) - 1, max(1, round(v / peak * (len(_SPARKS) - 1))))] for v in values)


def _watch(build: Any, interval: float, title: str) -> None:
    """Redraw ``build()`` every ``interval`` seconds until Ctrl+C."""
    from rich.live import Live

    interval = max(interval, 0.5)
    try:
        with Live(build(), console=console, refresh_per_second=4, screen=False) as live:
            while True:
                time.sleep(interval)
                stamp = Text(f"\n{title} · refreshed {datetime.now():%H:%M:%S} · every {interval:g}s · Ctrl+C to stop", style="dim")
                live.update(Group(build(), stamp))
    except KeyboardInterrupt:
        pass


def _jobs_table(rows: list[dict[str, Any]]) -> Table:
    table = Table(box=None, header_style="bold dim", pad_edge=False)
    for column in ("JOB", "FUNCTION", "PROVIDER", "STATE", "DURATION", "COST", "CREATED"):
        table.add_column(column, justify="right" if column in ("DURATION", "COST") else "left", no_wrap=column != "FUNCTION")
    for job in rows:
        attempt = f" [dim]#{job['attempt']}[/]" if job["attempt"] > 1 else ""
        where = escape(job["provider"]) + (f"[dim]/{escape(job['offer'])}[/]" if job["offer"] else "")
        cost = job.get("cost_usd")
        table.add_row(
            job["job_id"] + attempt,
            escape(job["function"] or "-"),
            where,
            _state(job),
            f"[dim]queued {_duration(job['queued_seconds'])}[/]" if job.get("queued_seconds") is not None else _duration(job["duration_seconds"]),
            "[dim]free[/]" if cost == 0 else _money(cost),
            _ago(job["created_at"]),
        )
    return table


def _quotas_table(rows: list[dict[str, Any]]) -> Table:
    table = Table(box=None, header_style="bold dim", pad_edge=False)
    for column in ("PROVIDER", "ALLOWANCE", "", "LEFT", "OF", "HELD", "RESETS", "SOURCE"):
        table.add_column(column, justify="right" if column in ("LEFT", "OF", "HELD") else "left", no_wrap=True)
    for q in rows:
        fmt = (lambda v: f"{v:.1f}h") if q["unit"] == "gpu_hours" else (lambda v: _money(v))
        if q.get("covered_by_credits") is not None:  # credits still cover the whole bill; the provider doesn't say what's left
            table.add_row(q["provider"], "credits", _bar(1.0, 16, "green"), "[green]covering[/]", "", "",
                          (q.get("resets_at") or "-")[:10], f"[dim]{_money(q['covered_by_credits'])} this month, $0 billed[/]")
            continue
        taken = (q["used"] + q["reserved"]) / q["limit"] if q["limit"] else 1.0
        style = "red" if taken >= 0.9 else "yellow" if taken >= 0.75 else BRAND
        when = q.get("expires_at") or q.get("resets_at")
        label = "expires " if q.get("expires_at") else ""
        name = q["name"].removeprefix(q["provider"] + "_").replace("_", " ")
        table.add_row(
            q["provider"],
            name,
            _bar(taken, 16, style),
            f"[bold]{fmt(q['remaining'])}[/]",
            fmt(q["limit"]),
            fmt(q["reserved"]) if q["reserved"] else "[dim]-[/]",
            label + (when[:10] if when else ("rolling 7d" if q.get("period") == "rolling_7d" else "-")),
            f"[dim]{q['source']}[/]",
        )
    return table


def _allowances(usage: dict[str, Any]) -> list[dict[str, Any]]:
    """Every provider's allowance rows, marking credit allowances whose credits still cover the whole bill."""
    rows = []
    for p in usage["providers"]:
        billing = p.get("billing") or {}
        covered = billing.get("billed_usd", 1) <= 0.005 and billing.get("credits_usd", 0) > 0
        for q in p["quotas"]:
            if covered and q["unit"] == "usd" and q["source"] == "provider" and q["used"] > q["limit"]:
                q = {**q, "covered_by_credits": billing["credits_usd"]}
            rows.append(q)
    return rows


def _usage_table(data: dict[str, Any]) -> Any:
    rows = [p for p in data["providers"] if p["jobs"] or p["connected"]]
    if not rows:
        return Text("No providers connected. Run `ncpt login` to set one up.", style="dim")
    table = Table(box=None, header_style="bold dim", pad_edge=False, title=f"Usage, last {data['days']:g} days", title_justify="left", title_style="bold")
    for column in ("PROVIDER", "JOBS", "RUNNING", "FAILED", "HOURS", "GPU H", "LIST COST", "", "PAID"):
        table.add_column(column, justify="left" if column in ("PROVIDER", "") else "right", no_wrap=True)
    peak = max((p["list_usd"] for p in rows), default=0)
    for p in rows:
        mark = "[green]●[/]" if p["connected"] else "[dim]○[/]"
        cost = "[dim]free[/]" if p["jobs"] and p["list_usd"] == 0 and not p["unknown_cost_jobs"] else _money(p["list_usd"]) + ("+" if p["unknown_cost_jobs"] else "")
        table.add_row(
            f"{mark} {p['provider']}",
            str(p["jobs"]),
            f"[cyan]{p['running']}[/]" if p["running"] else "[dim]0[/]",
            f"[red]{p['failed']}[/]" if p["failed"] else "[dim]0[/]",
            _hours(p["hours"]),
            _hours(p["gpu_hours"]) if p["gpu_hours"] else "[dim]-[/]",
            cost,
            _bar(p["list_usd"] / peak, 10) if peak else Text(""),
            _money(p["paid_usd"]) if p["paid_usd"] > 0.005 else "[dim]$0[/]",
        )
    t = data["totals"]
    if len(rows) > 1:
        table.add_section()
        table.add_row("[bold]total[/]", str(t["jobs"]), str(t["running"]), str(t["failed"]), _hours(t["hours"]), _hours(t["gpu_hours"]), _money(t["list_usd"]), "", _money(t["paid_usd"]))
    return table


def _overview(summary: dict[str, Any], usage: dict[str, Any], jobs: list[dict[str, Any]]) -> Any:
    w = summary["window"]
    days = summary["daily"]
    parts: list[Any] = []
    header = Text.assemble(
        ("neocompute ", "bold"), (summary["version"], "dim"),
        ("  ·  default ", "dim"), summary["default_provider"],
        ("  ·  free only ", "dim"), ("on", "green") if summary["free_only"] else ("off", "yellow"),
        ("  ·  last ", "dim"), f"{w['days']} days",
    )  # fmt: skip
    parts.append(header)

    def stat(label: str, value: str, note: str = "") -> Text:
        return Text.assemble((label + "\n", "dim"), (value, "bold"), (f"  {note}" if note else "", "dim"))

    finished = w["succeeded"] + w["failed"]
    rate = "-" if w["success_rate"] is None else f"{w['success_rate'] * 100:.0f}%"
    grid = Table.grid(padding=(0, 4))
    for _ in range(5):
        grid.add_column()
    grid.add_row(
        stat("jobs", str(w["jobs"]), f"{w['active']} active"),
        stat("success", rate, f"{w['failed']} failed of {finished}" if finished else ""),
        stat("GPU hours", _hours(w["gpu_hours"]), f"{_hours(w['hours'])} total"),
        stat("spend (list)", _money(w["list_usd"]), f"{_money(usage['totals']['paid_usd'])} paid"),
        stat("running now", str(summary["running"])),
    )
    parts += [Text(), grid, Text()]

    totals = [d["succeeded"] + d["failed"] + d["other"] for d in days]
    spark = Text.assemble(("jobs/day  ", "dim"), (_spark(totals), BRAND), (f"  peak {max(totals, default=0)}", "dim"))
    failed_days = "".join("▔" if d["failed"] else " " for d in days)
    parts.append(spark)
    if any(d["failed"] for d in days):
        parts.append(Text.assemble(("          ", ""), (failed_days, "red"), ("  days with failures", "dim")))
    parts.append(Text(f"          {days[0]['date'][5:]}{' ' * max(0, len(days) - 10)}{days[-1]['date'][5:]}", style="dim"))
    parts.append(Text())

    parts.append(_usage_table(usage))
    quotas = _allowances(usage)
    if quotas:
        parts += [Text(), Text("Free allowances", style="bold"), _quotas_table(quotas)]

    active = [j for j in jobs if j["state"] in ("submitting", "pending", "running")]
    if active:
        parts += [Text(), Text(f"Running now ({len(active)})", style="bold"), _jobs_table(active[:10])]
    since = datetime.now(timezone.utc) - timedelta(days=min(w["days"], 7))
    failures = [j for j in jobs if j["state"] == "failed" and datetime.fromisoformat(j["created_at"]) >= since][:5]
    if failures:
        parts += [Text(), Text("Recent failures", style="bold")]
        for j in failures:
            parts.append(Text.from_markup(
                f"  [red]✗[/] {escape(j['function'] or '-')} [dim]{j['job_id']} on {escape(j['provider'])} · {_ago(j['created_at'])}[/]"
                + (f"\n    [dim]{escape((j['message'] or j['failure'] or '')[:160])}[/]" if j["message"] or j["failure"] else "")
            ))
        parts.append(Text("  ncpt status ID for details, ncpt logs ID for output", style="dim"))
    return Group(*parts)


def _choices_table(data: dict[str, Any]) -> Any:
    if not data["choices"]:
        return Text("No offers: no provider is set up here. Run `ncpt login`.", style="dim")
    table = Table(box=None, header_style="bold dim", pad_edge=False, title="Hardware on offer", title_justify="left", title_style="bold")
    for column in ("MODEL", "FROM", "OFFERS", "GPU COUNTS", "PROVIDERS"):
        table.add_column(column, justify="right" if column in ("FROM", "OFFERS") else "left", no_wrap=column != "PROVIDERS")
    for c in data["choices"]:
        price = c["min_per_gpu_hour"]
        unit = "/h" if c["family"] == "cpu" else "/GPU·h"
        table.add_row(
            "CPU only" if c["family"] == "cpu" else c["family"],
            "-" if price is None else "[green]free[/]" if price == 0 else _money(price, exact=True) + f"[dim]{unit}[/]",
            str(c["offers"]),
            ", ".join(f"{n}×" for n in c["counts"]) or "-",
            ", ".join(c["providers"]),
        )
    return table


_STOCK_NOTE = {"high": "[dim]plenty free[/]", "medium": "[dim]some free[/]", "low": "[yellow]few free[/]"}
_TIERS = {"free": "[green]free[/]", "free quota": "[green]free allowance[/]", "credits": "[cyan]credits[/]", "paid": "paid", "unknown": "[yellow]price unknown[/]"}


def _prices_table(data: dict[str, Any], sort: str) -> Any:
    q = data["query"]
    gpu = q["gpu"] != "cpu"
    rows = data["rows"]
    hours = q["hours"]
    if not rows:
        hint = " Lower --cpu/--memory, or" if q["cpu"] or q["memory"] else ""
        return Text(f"No offers match.{hint} Run `ncpt prices` to see what's on offer.", style="yellow")
    key = {"auto": "per_gpu_hour_usd" if gpu else "hourly_usd", "hour": "hourly_usd", "gpu-hour": "per_gpu_hour_usd", "yours": "your_usd"}[sort]
    if key == "per_gpu_hour_usd" and not gpu:
        key = "hourly_usd"
    rows = sorted(rows, key=lambda r: (not r["available"], r[key] is None, r[key] or 0))
    peak = max((r[key] or 0 for r in rows), default=0)
    what = "CPU only" if not gpu else q["gpu"] + (f" ×{q['gpu_count']}" if q["gpu_count"] else "")
    title = f"{what} · {_hours(hours)} run · sorted by {key.replace('_usd', '').replace('_', ' ')}"
    table = Table(box=None, header_style="bold dim", pad_edge=False, title=title, title_justify="left", title_style="bold")
    columns = ["PROVIDER / OFFER", "GPUS" if gpu else None, "VCPU", "MEM", "PER HOUR", "PER GPU·H" if gpu else None, "", f"LIST {_hours(hours)}", f"YOU PAY {_hours(hours)}", "NOTES"]
    for column in [c for c in columns if c is not None]:
        table.add_column(column, justify="left" if column in ("PROVIDER / OFFER", "", "NOTES", "GPUS") else "right", no_wrap=column != "NOTES")
    for r in rows:
        notes = [_TIERS.get(r["tier"], r["tier"])]
        if r["covered_hours"]:
            notes.append(f"[dim]{_hours(r['covered_hours'])} covered[/]")
        if r.get("stock"):
            notes.append(_STOCK_NOTE.get(r["stock"], r["stock"]))
        if not r["available"]:
            notes = [f"[red]unavailable[/] [dim]{escape(r['unavailable_reason'] or '')}[/]"]
        elif r["free_only_blocks"]:
            notes.append("[yellow]blocked by free_only[/]")
        if not r["in_auto"]:
            notes.append("[dim]not in auto[/]")
        value = r[key]
        cells = [
            f"[bold]{escape(r['provider'])}[/] [dim]/[/] {escape(r['offer'])}",
            (f"{r['gpu_count']}× {r['vram_gb']:g}GB" if r["vram_gb"] else f"{r['gpu_count']}×") if gpu else None,
            f"{r['cpu']:g}" if r["cpu"] else "-",
            f"{r['memory_gb']:g}G" if r["memory_gb"] else "-",
            _rate(r["hourly_usd"]) + ("*" if r["metered"] else ""),
            _money(r["per_gpu_hour_usd"], exact=True) if gpu else None,
            _bar(value / peak, 14, BRAND if r["available"] else "bright_black") if peak and value is not None else Text("free" if value == 0 else "", style="green"),
            _money(r["list_usd"]),
            f"[bold]{_money(r['your_usd'])}[/]" if r["your_usd"] is not None
            else f"[yellow]only {_hours(r['covered_hours'])}[/]" if r["covered_hours"] else "[dim]-[/]",
            " ".join(notes),
        ]
        table.add_row(*[c for c in cells if c is not None])
    parts: list[Any] = [table]
    if any(r["metered"] for r in rows):
        parts.append(Text("* usage-billed: priced for --cpu and --memory (1 each if not given)", style="dim"))
    if data["free_only"] and any(r["free_only_blocks"] for r in rows):
        parts.append(Text("free_only is on: the scheduler won't use paid offers.", style="dim"))
    return Group(*parts)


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
        ("ncpt login kaggle", "log in to a provider (any name from the list above)"),
        ("ncpt prices T4", "compare what a GPU costs on every provider you have"),
        ("ncpt dashboard", "watch jobs, allowances and prices in the browser"),
    ):
        console.print(f"  [{BRAND}]{command:<18}[/] [dim]{what}[/]")


@app.command()
def jobs(
    state: Optional[str] = typer.Option(None, help="Only jobs in this state (pending, running, succeeded, ...)."),
    provider: Optional[str] = typer.Option(None, help="Only jobs on this provider."),
    function: Optional[str] = typer.Option(None, help="Only this function (as 'app.function')."),
    limit: int = typer.Option(25, "--limit", "-n"),
    refresh: bool = typer.Option(True, help="Ask providers about unfinished jobs first."),
    watch: bool = typer.Option(False, "--watch", "-w", help="Keep the list on screen, refreshed, until Ctrl+C."),
    interval: float = typer.Option(3.0, help="Seconds between refreshes with --watch."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List recent jobs."""
    if state is not None and state not in _STATES:
        _fail(f"unknown state {state!r}; expected one of: {', '.join(_STATES)}")

    def build() -> Any:
        if refresh:
            _run(admin.refresh_unfinished())
        rows = admin.list_jobs(state=state, provider=provider, function=function, limit=limit)
        if not rows:
            return Text("No jobs match." if state or provider or function else "No jobs yet.", style="dim")
        return _jobs_table(rows)

    if as_json:
        if refresh:
            _run(admin.refresh_unfinished())
        _print_json(admin.list_jobs(state=state, provider=provider, function=function, limit=limit))
        return
    if watch:
        _watch(build, interval, title="jobs")
        return
    console.print(build())


@app.command()
def status(
    identifier: Optional[str] = typer.Argument(None, help="A job id or call id; omit for the overview."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show one job, refreshed from its provider, with every attempt of its call. Without an id: the overview."""
    if identifier is None:
        overview(days=14, watch=False, interval=5.0, as_json=as_json)
        return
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
    if detail.get("queued_seconds") is not None:
        table.add_row("queued", f"{_duration(detail['queued_seconds'])} [dim](not counted as usage)[/]")
    else:
        table.add_row("ran for", _duration(detail["duration_seconds"]))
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
def quotas(as_json: bool = typer.Option(False, "--json")) -> None:
    """Show free allowances: used, held by running jobs, and left."""
    rows = _run(admin.quotas_overview())
    if as_json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]No quota-tracked providers are set up.[/]")
        return
    console.print(_quotas_table(rows))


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
def overview(
    days: int = typer.Option(14, "--days", "-d", help="Range for counts, hours and spend.", min=1, max=366),
    watch: bool = typer.Option(False, "--watch", "-w", help="Keep it on screen, refreshed, until Ctrl+C."),
    interval: float = typer.Option(5.0, help="Seconds between refreshes with --watch."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Everything at a glance: jobs, success rate, spend, free allowances, running jobs and recent failures."""
    if as_json:
        _run(admin.refresh_unfinished())
        _print_json({"summary": admin.summary(days=days), "usage": _run(admin.usage_overview(days))})
        return
    usage_cache: dict[str, Any] = {}

    def build() -> Any:
        _run(admin.refresh_unfinished())
        now = time.monotonic()
        if not usage_cache or now - usage_cache["at"] > 60:  # provider billing APIs: at most once a minute
            usage_cache.update(at=now, value=_run(admin.usage_overview(days)))
        return _overview(admin.summary(days=days), usage_cache["value"], admin.list_jobs(limit=500))

    if watch:
        _watch(build, interval, title="overview")
        return
    console.print(build())


@app.command()
def usage(
    days: int = typer.Option(30, "--days", "-d", help="Range, in days (today included).", min=1, max=366),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Jobs, hours and cost per provider, with each provider's free allowances."""
    data = _run(admin.usage_overview(days))
    if as_json:
        _print_json(data)
        return
    console.print(_usage_table(data))
    quotas = _allowances(data)
    if quotas:
        console.print()
        console.print(_quotas_table(quotas))
    for p in data["providers"]:
        if p["quota_error"]:
            console.print(f"[yellow]{p['provider']}:[/] could not read allowances: {escape(p['quota_error'])}")


@app.command()
def prices(
    gpu: Optional[str] = typer.Argument(None, help="GPU model (T4, A100, H100, ...) or 'cpu'. Omit to list what's on offer."),
    count: Optional[int] = typer.Option(None, "--count", "-c", help="Only offers with exactly this many GPUs.", min=1),
    cpu: Optional[float] = typer.Option(None, help="At least this many vCPUs (also what usage-billed offers are priced for).", min=0),
    memory: Optional[float] = typer.Option(None, help="At least this many GB of memory.", min=0),
    hours: float = typer.Option(1.0, "--hours", "-H", help="Price a run this long, after your free allowances.", min=0),
    sort: str = typer.Option("auto", help="Sort by: auto, hour, gpu-hour or yours."),
    all_offers: bool = typer.Option(False, "--all", help="Include offers that are unavailable right now."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Compare prices for one kind of hardware across every provider set up here, cheapest first.

    Reads offers from every ready provider (this calls their APIs), not only those in auto_providers.
    """
    if sort not in ("auto", "hour", "gpu-hour", "yours"):
        _fail(f"unknown sort {sort!r}; expected auto, hour, gpu-hour or yours")
    with err.status("Reading offers from your providers…"):
        catalog = _run(admin.offer_catalog())
    data = admin.compare_prices(
        catalog, gpu=gpu, gpu_count=count, cpu=cpu, memory=memory, hours=hours, include_unavailable=all_offers
    )
    if as_json:
        _print_json(data)
        return
    offered = [c["family"] for c in data["choices"]]
    if gpu is not None and data["query"]["gpu"] not in offered:
        listed = ", ".join("cpu" if f == "cpu" else f for f in offered) or "nothing (no provider is set up)"
        _fail(f"no provider set up here offers {gpu!r}; on offer: {listed}")
    if gpu is None:
        console.print(_choices_table(data))
        console.print("\n[dim]Compare one with[/] ncpt prices T4 [dim](or[/] ncpt prices cpu[dim]).[/]")
    else:
        console.print(_prices_table(data, sort))
    if data["providers_missing"]:
        names = ", ".join(m["name"] for m in data["providers_missing"])
        console.print(f"\n[dim]Not compared (not set up here):[/] {names}[dim]. `ncpt providers` says why.[/]")


@app.command()
def dashboard(
    host: str = typer.Option("127.0.0.1", help="Address to listen on. Keep the default unless you know why."),
    port: int = typer.Option(8765, help="Port; 0 picks a free one."),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open it in the browser."),
) -> None:
    """Open the dashboard: jobs, quotas, providers and volumes in the browser."""
    from neocompute.dashboard import serve

    _banner()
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

provider = "auto"          # or "local", "ssh", "kaggle", "modal", ...
free_only = true           # never spend money
# auto_providers = ["local", "kaggle", "modal"]
# home = "hf://buckets/me/neocompute"     # shared writable volumes and checkpoints (or gs://, s3://)
# max_attempts = 3                       # failover after infrastructure failures

# [providers.ssh]                        # a machine of your own; or `ncpt login ssh`
# host = "me@gpu-box"
# max_concurrency = 1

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

# [providers.runpod]                     # paid GPU pods; `ncpt login runpod`; needs free_only = false
# clouds = ["secure"]                    # add "community" for cheaper pods on hosts' own machines
# volume_datacenter = "US-KS-2"          # keep datasets and models on a network volume there (secure only)

# [providers.vast]                       # paid GPU market; `ncpt login vast`; needs free_only = false
# clouds = ["secure"]                    # add "community" for verified hosts outside datacenters
# min_reliability = 0.95
# volume_gb = 50                         # keep datasets and models on a volume; pins jobs to its machine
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
    path.write_text(_TEMPLATE, encoding="utf-8")
    console.print(f"Wrote {path}")


def main() -> None:
    try:
        app()
    except ComputeError as exc:
        err.print(f"[red]error:[/] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()

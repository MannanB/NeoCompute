"""``ncpt prices`` and ``ncpt plan``: what hardware costs and where a job would go."""

from __future__ import annotations

from typing import Any, Optional

import typer
from rich.console import Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from neocompute import admin
from neocompute.cli.ui import BRAND, _bar, _fail, _hours, _money, _print_json, _rate, _run, console, err

app = typer.Typer()

_STOCK_NOTE = {"high": "[dim]plenty free[/]", "medium": "[dim]some free[/]", "low": "[yellow]few free[/]"}
_TIERS = {"free": "[green]free[/]", "credits": "[cyan]credits[/]", "paid": "paid", "unknown": "[yellow]price unknown[/]"}


def _choices_table(data: dict[str, Any]) -> Any:
    if not data["choices"]:
        return Text("No offers: no provider is set up here. Run `ncpt login`.", style="dim")
    table = Table(box=None, header_style="bold dim", pad_edge=False, title="Hardware on offer", title_justify="left", title_style="bold")
    spot = any(c["min_spot_per_gpu_hour"] is not None for c in data["choices"])
    for column in ("MODEL", "FROM", *(["SPOT FROM"] if spot else []), "OFFERS", "GPU COUNTS", "PROVIDERS"):
        table.add_column(column, justify="right" if column in ("FROM", "SPOT FROM", "OFFERS") else "left", no_wrap=column != "PROVIDERS")
    for c in data["choices"]:
        unit = "/h" if c["family"] == "cpu" else "/GPU·h"

        def price(value: float | None) -> str:
            return "-" if value is None else "[green]free[/]" if value == 0 else _money(value, exact=True) + f"[dim]{unit}[/]"

        table.add_row(
            "CPU only" if c["family"] == "cpu" else c["family"],
            price(c["min_per_gpu_hour"]),
            *([price(c["min_spot_per_gpu_hour"])] if spot else []),
            str(c["offers"]),
            ", ".join(f"{n}×" for n in c["counts"]) or "-",
            ", ".join(c["providers"]),
        )
    return table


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
        if r["spot"]:
            notes.append("[magenta]spot[/]" + (f" [green]-{r['spot_saves']:.0%}[/]" if (r["spot_saves"] or 0) > 0 else ""))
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
    if any(r["spot"] for r in rows):
        parts.append(Text("spot: can be taken back at any time; used only by functions with spot=True", style="dim"))
    if data["free_only"] and any(r["free_only_blocks"] for r in rows):
        parts.append(Text("free_only is on: the scheduler won't use paid offers.", style="dim"))
    return Group(*parts)


@app.command()
def prices(
    gpu: Optional[str] = typer.Argument(None, help="GPU model (T4, A100, H100, ...) or 'cpu'. Omit to list what's on offer."),
    count: Optional[int] = typer.Option(None, "--count", "-c", help="Only offers with exactly this many GPUs.", min=1),
    cpu: Optional[float] = typer.Option(None, help="At least this many vCPUs (also what usage-billed offers are priced for).", min=0),
    memory: Optional[float] = typer.Option(None, help="At least this many GB of memory.", min=0),
    hours: float = typer.Option(1.0, "--hours", "-H", help="Price a run this long, after your free credits.", min=0),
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
def plan(
    gpu: Optional[str] = typer.Option(None, help="GPU count or type, e.g. 1, T4, A100."),
    cpu: Optional[float] = typer.Option(None),
    memory: Optional[float] = typer.Option(None, help="GB."),
    timeout: int = typer.Option(3600, help="Seconds; quotas must cover all of it."),
    provider: Optional[str] = typer.Option(None, help="Plan for one provider instead of 'auto'."),
    spot: Optional[str] = typer.Option(None, help="Allow spot machines: yes, no or only. Default: your config."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show where a job with these requirements would run, and why not elsewhere."""
    gpu_value: Any = int(gpu) if gpu and gpu.isdigit() else gpu
    modes: dict[Optional[str], Any] = {None: None, "yes": True, "no": False, "only": "only"}
    if spot not in modes:
        _fail(f"--spot must be yes, no or only, not {spot!r}")
    data = _run(admin.plan_overview(gpu=gpu_value, cpu=cpu, memory=memory, timeout=timeout, provider=provider, spot=modes[spot]))
    if as_json:
        _print_json(data)
        return
    if data["candidates"]:
        console.print("[bold]Candidates[/] (best first)")
        for i, c in enumerate(data["candidates"]):
            cost = "unknown" if c["hourly_cost"] is None else f"${c['hourly_cost']:.3f}/h"
            arrow = "[green]→[/]" if i == 0 else " "
            taken = f", taken back {c['preemptions']}x in the last hour" if c["preemptions"] else ""
            console.print(f" {arrow} {c['provider']}/{c['offer']}  [dim]{c['tier']}, {cost}{taken}[/]")
    else:
        console.print("[yellow]No eligible offer.[/]")
    if data["rejected"] or data["busy"]:
        console.print("\n[bold]Not used[/]")
        for line in data["rejected"]:
            console.print(f"   [dim]{line}[/]")
        for name in data["busy"]:
            console.print(f"   [dim]{name}: at concurrency limit[/]")

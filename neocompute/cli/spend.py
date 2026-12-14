"""``ncpt overview``, ``ncpt spend`` and ``ncpt quotas``: how things stand and where the money went."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import typer
from rich.console import Group
from rich.markup import escape
from rich.text import Text

from neocompute import admin
from neocompute.cli.jobs import _jobs_table
from neocompute.cli.ui import BRAND, _ago, _bar, _fail, _hours, _money, _plain_table, _print_json, _run, _spark, _watch, console

app = typer.Typer()

_BY = {"provider": "PROVIDER", "function": "FUNCTION", "gpu": "GPU"}


def _credits_table(providers: list[dict[str, Any]]) -> Any:
    table = _plain_table("PROVIDER", "CREDIT", "", "LEFT", "OF", "HELD", "RESETS", "SOURCE", right=("LEFT", "OF", "HELD"))
    for p in providers:
        billing = p["billing"] or {}
        for q in p["credits"]:
            when = q["expires_at"] or q["resets_at"]
            if q["source"] == "provider" and q["used"] > q["limit"] and billing.get("billed_usd", 1) <= 0.005 and billing.get("credits_usd", 0) > 0:
                # Credits still cover the whole bill; the provider doesn't say how much is left.
                table.add_row(p["provider"], "credits", _bar(1.0, 16, "green"), "[green]covering[/]", "", "", (when or "-")[:10],
                              f"[dim]{_money(billing['credits_usd'])} this month, $0 billed[/]")  # fmt: skip
                continue
            taken = (q["used"] + q["reserved"]) / q["limit"] if q["limit"] else 1.0
            table.add_row(
                p["provider"],
                q["name"].removeprefix(p["provider"] + "_").replace("_", " "),
                _bar(taken, 16, "red" if taken >= 0.9 else "yellow" if taken >= 0.75 else BRAND),
                f"[bold]{_money(q['remaining'])}[/]",
                _money(q["limit"]),
                _money(q["reserved"]) if q["reserved"] else "[dim]-[/]",
                ("expires " if q["expires_at"] else "") + (when[:10] if when else "-"),
                f"[dim]{q['source']}[/]",
            )
    return table


def _spend_table(data: dict[str, Any], by: str) -> Any:
    rows = data["groups"][by]
    if not rows:
        return Text("No jobs in this range.", style="dim")
    columns = (_BY[by], "JOBS", "FAILED", "HOURS", "GPU H", "COST", "", "CREDITS", "YOU PAID")
    table = _plain_table(*columns, right=tuple(c for c in columns if c not in (_BY[by], "")), title=f"Spend by {by}, last {data['days']} days")
    peak = max(r["usd"] for r in rows)

    def add(label: str, r: dict[str, Any], bar: Any) -> None:
        unknown = "+" if r["unknown_cost_jobs"] else ""
        table.add_row(
            label,
            str(r["jobs"]) + (f" [cyan]({r['active']} active)[/]" if r["active"] else ""),
            f"[red]{r['failed']}[/]" if r["failed"] else "[dim]0[/]",
            _hours(r["hours"]),
            _hours(r["gpu_hours"]) if r["gpu_hours"] else "[dim]-[/]",
            "[dim]free[/]" if not r["usd"] and not unknown else _money(r["usd"]) + unknown,
            bar,
            _money(r["credits_usd"]) if r["credits_usd"] else "[dim]-[/]",
            f"[bold]{_money(r['paid_usd'])}[/]" if r["paid_usd"] else "[dim]$0[/]",
        )

    for r in rows:
        add(escape(r["name"]), r, _bar(r["usd"] / peak, 10) if peak else Text(""))
    if len(rows) > 1:
        table.add_section()
        add("[bold]total[/]", data["totals"], Text(""))
    parts: list[Any] = [table]
    if data["totals"]["unknown_cost_jobs"]:
        parts.append(Text(f"+ {data['totals']['unknown_cost_jobs']} job(s) had no known price and aren't counted", style="dim"))
    return Group(*parts)


def _month_line(data: dict[str, Any]) -> Text:
    month, now = data["month"], data["now"]
    line = Text.assemble(
        ("This month  ", "dim"), (_money(month["paid_usd"]), "bold"), (" paid by you, ", "dim"),
        _money(month["credits_usd"]), (" covered by credits", "dim"),
    )  # fmt: skip
    if now["running"]:
        line.append_text(Text.assemble(("  ·  running now ", "dim"), (f"{_money(now['usd_per_hour'], exact=True)}/h", "bold"), (f" across {now['running']} job(s)", "dim")))
    return line


def _overview(summary: dict[str, Any], spend: dict[str, Any], credits: list[dict[str, Any]], jobs: list[dict[str, Any]]) -> Any:
    t, days = spend["totals"], spend["daily"]
    header = Text.assemble(
        ("neocompute ", "bold"), (summary["version"], "dim"),
        ("  ·  default ", "dim"), summary["default_provider"],
        ("  ·  free only ", "dim"), ("on", "green") if summary["free_only"] else ("off", "yellow"),
        ("  ·  last ", "dim"), f"{spend['days']} days",
    )  # fmt: skip

    def stat(label: str, value: str, note: str = "") -> Text:
        return Text.assemble((label + "\n", "dim"), (value, "bold"), (f"  {note}" if note else "", "dim"))

    finished = t["succeeded"] + t["failed"]
    grid = _plain_table("", "", "", "", "")
    grid.show_header, grid.padding = False, (0, 4, 0, 0)
    grid.add_row(
        stat("you paid", _money(t["paid_usd"]), f"{_money(t['credits_usd'])} from credits"),
        stat("jobs", str(t["jobs"]), f"{t['active']} active"),
        stat("success", "-" if t["success_rate"] is None else f"{t['success_rate'] * 100:.0f}%", f"{t['failed']} failed of {finished}" if finished else ""),
        stat("GPU hours", _hours(t["gpu_hours"]), f"{_hours(t['hours'])} total"),
        stat("running now", str(summary["running"])),
    )
    per_day = [d["jobs"] for d in days]
    parts: list[Any] = [
        header, Text(), grid, Text(), _month_line(spend), Text(),
        Text.assemble(("jobs/day  ", "dim"), (_spark(per_day), BRAND), (f"  peak {max(per_day)}", "dim")),
    ]  # fmt: skip
    if t["usd"]:
        costs = [d["usd"] for d in days]
        parts.append(Text.assemble(("cost/day  ", "dim"), (_spark(costs), BRAND), (f"  peak {_money(max(costs))}", "dim")))
    parts.append(Text(f"          {days[0]['date'][5:]}{' ' * max(0, len(days) - 10)}{days[-1]['date'][5:]}", style="dim"))
    parts += [Text(), _spend_table(spend, "provider")]
    if any(p["credits"] for p in credits):
        parts += [Text(), Text("Free credits", style="bold"), _credits_table(credits)]

    active = [j for j in jobs if j["state"] in ("submitting", "pending", "running")]
    if active:
        parts += [Text(), Text(f"Running now ({len(active)})", style="bold"), _jobs_table(active[:10])]
    since = datetime.now(timezone.utc) - timedelta(days=min(spend["days"], 7))
    failures = [j for j in jobs if j["state"] == "failed" and j["failure"] != "preempted" and datetime.fromisoformat(j["created_at"]) >= since][:5]
    if failures:
        parts += [Text(), Text("Recent failures", style="bold")]
        for j in failures:
            parts.append(Text.from_markup(
                f"  [red]✗[/] {escape(j['function'] or '-')} [dim]{j['job_id']} on {escape(j['provider'])} · {_ago(j['created_at'])}[/]"
                + (f"\n    [dim]{escape((j['message'] or j['failure'] or '')[:160])}[/]" if j["message"] or j["failure"] else "")
            ))
        parts.append(Text("  ncpt status ID for details, ncpt logs ID for output", style="dim"))
    return Group(*parts)


@app.command()
def overview(
    days: int = typer.Option(14, "--days", "-d", help="Range for counts, hours and spend.", min=1, max=366),
    watch: bool = typer.Option(False, "--watch", "-w", help="Keep it on screen, refreshed, until Ctrl+C."),
    interval: float = typer.Option(5.0, help="Seconds between refreshes with --watch."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Everything at a glance: spend, jobs, free credits, running jobs and recent failures."""
    if as_json:
        _run(admin.refresh_unfinished())
        _print_json({"summary": admin.summary(), "spend": admin.spend(days), "credits": _run(admin.credits())})
        return
    cache: dict[str, Any] = {}

    def build() -> Any:
        _run(admin.refresh_unfinished())
        now = time.monotonic()
        if not cache or now - cache["at"] > 60:  # provider billing APIs: at most once a minute
            cache.update(at=now, value=_run(admin.credits()))
        return _overview(admin.summary(), admin.spend(days), cache["value"], admin.list_jobs(limit=500))

    if watch:
        _watch(build, interval, title="overview")
        return
    console.print(build())


@app.command()
def spend(
    by: str = typer.Option("provider", "--by", "-b", help="Break it down by provider, function or gpu."),
    days: int = typer.Option(30, "--days", "-d", help="Range, in days (today included).", min=1, max=366),
    calls: int = typer.Option(5, "--calls", help="How many of the most expensive calls to list.", min=0),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """What your jobs cost, where it went, and how much of it credits paid."""
    if by not in _BY:
        _fail(f"unknown --by {by!r}; expected provider, function or gpu")
    _run(admin.refresh_unfinished())
    data = admin.spend(days, calls=calls)
    if as_json:
        _print_json(data)
        return
    console.print(_month_line(data))
    console.print()
    console.print(_spend_table(data, by))
    if data["calls"]:
        table = _plain_table("CALL", "FUNCTION", "WHERE", "HOURS", "COST", "STARTED", right=("HOURS", "COST"), wrap=("FUNCTION",), title="Most expensive calls")
        for c in data["calls"]:
            attempts = f" [dim]{c['jobs']} attempts[/]" if c["jobs"] > 1 else ""
            table.add_row(c["call_id"], escape(c["function"] or "-") + attempts, " → ".join(c["providers"]), _hours(c["hours"]), _money(c["usd"]), _ago(c["created_at"]))
        console.print()
        console.print(table)
    console.print("\n[dim]An estimate from run time and hourly price; storage and start-up time are on your provider's bill.[/]")


@app.command()
def quotas(as_json: bool = typer.Option(False, "--json")) -> None:
    """Show free credits: used, held by running jobs, and left."""
    rows = _run(admin.credits())
    if as_json:
        _print_json(rows)
        return
    if not any(p["credits"] for p in rows):
        console.print("[dim]No provider with free credits is set up.[/]")
    else:
        console.print(_credits_table(rows))
    for p in rows:
        if p["error"]:
            console.print(f"[yellow]{p['provider']}:[/] could not read credits: {escape(p['error'])}")

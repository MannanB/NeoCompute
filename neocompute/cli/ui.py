"""How the command line looks: the logo, numbers, meters and live views."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

import typer
from rich.console import Console, Group
from rich.table import Table
from rich.text import Text

from neocompute import __version__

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

_STATE_STYLE: dict[str, str] = {
    "succeeded": "green",
    "failed": "red",
    "cancelled": "yellow",
    "running": "cyan",
    "pending": BRAND,
    "submitting": BRAND,
}
_SPARKS = "▁▂▃▄▅▆▇█"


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


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _print_json(data: Any) -> None:
    console.print_json(json.dumps(data, default=str))


def _fail(message: str, code: int = 1) -> None:
    err.print(f"[red]error:[/] {message}")
    raise typer.Exit(code)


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
    if state == "failed" and job.get("failure") == "preempted":
        return "[yellow]preempted[/]"
    label = state if not job.get("failure") or state != "failed" else f"failed ({job['failure']})"
    return f"[{_STATE_STYLE.get(state, 'white')}]{label}[/]"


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


def _plain_table(*columns: str, right: tuple[str, ...] = (), wrap: tuple[str, ...] = (), title: str | None = None) -> Table:
    table = Table(box=None, header_style="bold dim", pad_edge=False, title=title, title_justify="left", title_style="bold")
    for column in columns:
        table.add_column(column, justify="right" if column in right else "left", no_wrap=column not in wrap)
    return table

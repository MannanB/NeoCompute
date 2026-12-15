"""Commands about jobs: list, status, logs, result, cancel, cleanup."""

from __future__ import annotations

import re
import sys
import time
from datetime import timedelta
from typing import Any, Optional

import typer
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from neocompute import admin
from neocompute.cli.ui import _ago, _duration, _fail, _money, _print_json, _run, _state, _watch, console
from neocompute.config import get_config
from neocompute.engine import detached
from neocompute.engine.call import FunctionCall, call_file
from neocompute.errors import ComputeError, JobNotFoundError

app = typer.Typer()

_STATES = ("submitting", "pending", "running", "succeeded", "failed", "cancelled")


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


def _seconds(text: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text.strip().lower())
    if not match:
        raise typer.BadParameter(f"{text!r} is not a duration; write 90m, 12h or 2d")
    return int(float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]])


@app.command(context_settings={"allow_interspersed_args": False})
def run(
    script: str = typer.Argument(help="The Python script to run, or file.py::function to call one function of it."),
    args: Optional[list[str]] = typer.Argument(None, help="Arguments for the script, or --name value options for the function."),
    detach: bool = typer.Option(False, "--detach", "-d", help="Run the script itself elsewhere, so you can close this machine."),
    on: Optional[str] = typer.Option(None, "--on", help="With --detach: the provider to run the script on, e.g. ssh for a machine of yours."),
    timeout: str = typer.Option("24h", "--timeout", help="With --detach: how long the script may take in all."),
    with_: Optional[list[str]] = typer.Option(None, "--with", help="With --detach: a package the script imports. Repeatable; also read from its '# /// script' block."),
    env: Optional[list[str]] = typer.Option(None, "--env", help="With --detach: pass this variable of your shell on. Repeatable."),
    providers: Optional[list[str]] = typer.Option(None, "--provider", "-p", help="With --detach: send only these providers' logins. Repeatable."),
) -> None:
    """Run a script, or one function of it; with --detach, on a machine that stays on after this one is closed.

    file.py::fn --x 3 calls fn remotely with x=3 (a @app.local_entrypoint or plain function runs here). A script
    with a @app.local_entrypoint that its own code doesn't call gets it called, with --name value options.

    A detached script runs as a small CPU job: on your own machine over SSH if you have one set up, else on
    Modal's free credit or a few cents a day at Hugging Face. It submits its jobs, waits for them and moves them when
    a machine is lost, exactly as it would here.
    """
    if not detach:
        from pathlib import Path

        from neocompute.cli import loader

        try:
            if "::" in script:
                value = loader.run_target(script, list(args or []))
                if value is not None:
                    console.print(repr(value), highlight=True)
            else:
                loader.run_script(Path(script), list(args or []))
        except ComputeError as exc:
            _fail("\n".join([str(exc), *getattr(exc, "__notes__", [])]))
        return
    if "::" in script:
        _fail("--detach runs a whole script; put the call in its main block")
    try:
        with console.status(f"Sending {escape(script)} to a machine that stays on..."):
            started = _run(
                detached.launch(script, args, on=on, timeout=_seconds(timeout), packages=with_, env=env, providers=providers)
            )
    except (ComputeError, OSError) as exc:
        _fail("\n".join([str(exc), *getattr(exc, "__notes__", [])]))
    price = "free" if not started.price_per_hour else f"{_money(started.price_per_hour, exact=True)}/h"
    console.print(f"[green]Detached.[/] {escape(script)} is running on [bold]{started.provider}[/] ({escape(started.offer)}, {price}) as [bold]{started.call_id}[/]")
    console.print("You can close this machine now.\n")
    console.print(f"  ncpt logs {started.call_id}     what the script prints")
    console.print(f"  ncpt status {started.call_id}   the jobs it started")
    console.print(f"  ncpt cancel {started.call_id}   stop it and its jobs\n")
    if started.sent:
        console.print(f"[dim]It was given your logins for: {', '.join(started.sent)}.[/]")
    for name, why in started.kept.items():
        console.print(f"[dim]It can't use {name}: {escape(why)}.[/]")


@app.command()
def status(
    identifier: Optional[str] = typer.Argument(None, help="A job id or call id; omit for the overview."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show one job, refreshed from its provider, with every attempt of its call. Without an id: the overview."""
    if identifier is None:
        from neocompute.cli.spend import overview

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
    for key in ("job_id", "call_id", "function", "provider", "offer", "gpu", "run"):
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
        table.add_row("credit", f"{detail['quota']}: ${used:.2f} {'used' if detail['consumed'] is not None else 'held'}")
    table.add_row("created", f"{detail['created_at']} ({_ago(detail['created_at'])})")
    console.print(table)
    last = detail["attempts"][-1] if detail["attempts"] else detail
    if last["failure"] == "preempted" and call_file(detail["call_id"]).exists():  # not given up on
        console.print(f"\n[yellow]Its spot machine was taken back.[/] The call resumes while something waits for it: ncpt result {detail['call_id']}")
    if len(detail["attempts"]) > 1:
        console.print("\n[bold]Attempts[/]")
        for a in detail["attempts"]:
            console.print(f"  #{a['attempt']} {a['job_id']} on {a['provider']}/{a['offer']}: {_state(a)} {a['message'] or ''}")
    if detail["started"]:
        console.print("\n[bold]Jobs it started[/]")
        console.print(_jobs_table(detail["started"]))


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

"""Running deployed functions on their schedules (see ``neocompute.api.schedule``).

State lives in the home (``schedules/state.json``): when each schedule last
ran, so any machine running ``tick`` continues where another left off.
"""

from __future__ import annotations

import json
import logging
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from neocompute._sync import run_sync
from neocompute.api import deploy
from neocompute.api.schedule import Schedule
from neocompute.config import get_config
from neocompute.engine.jobcontext import home_storage

log = logging.getLogger("neocompute")

STATE_KEY = "schedules/state.json"
CRON_MARK = "# neocompute schedule"


@dataclass
class Due:
    app: str
    function: str
    schedule: str
    last: datetime
    next: datetime


def _read_state() -> dict[str, Any]:
    try:
        return json.loads(run_sync(home_storage(get_config()).get(STATE_KEY)))
    except (FileNotFoundError, ValueError):
        return {}


def _write_state(state: dict[str, Any]) -> None:
    run_sync(home_storage(get_config()).put(STATE_KEY, json.dumps(state, indent=2).encode()))


def schedules(now: datetime | None = None) -> list[Due]:
    """Every scheduled function of every deployment, with when it runs next."""
    now = now or datetime.now(timezone.utc)
    state = _read_state()
    found: list[Due] = []
    for manifest in deploy.list_deployments():
        app = manifest["app"]
        for key, since in manifest.get("schedule_since", {}).items():
            try:
                function = deploy.function_from_name(app, key)
            except Exception as exc:
                log.warning("Schedule %s.%s: could not load it (%s)", app, key, exc)
                continue
            schedule: Schedule | None = getattr(function, "schedule", None)
            if schedule is None:
                continue
            last = datetime.fromisoformat(state.get(f"{app}/{key}", {}).get("last", since))
            found.append(Due(app, key, schedule.describe(), last, schedule.next_after(last)))
    return found


def tick(now: datetime | None = None) -> list[tuple[str, str]]:
    """Start every function whose time has come; returns ``(app.function, call id)`` for each."""
    now = now or datetime.now(timezone.utc)
    started: list[tuple[str, str]] = []
    state = _read_state()
    for due in schedules(now):
        if due.next > now:
            continue
        name = f"{due.app}/{due.function}"
        state[name] = {"last": now.isoformat(), "call_id": None}
        _write_state(state)  # first, so a second ticker starting at once skips it
        try:
            call = deploy.function_from_name(due.app, due.function).spawn()
        except Exception as exc:
            log.error("Schedule %s: could not start it: %s", name, exc)
            state[name]["error"] = f"{type(exc).__name__}: {exc}"
        else:
            state[name]["call_id"] = call.call_id
            started.append((f"{due.app}.{due.function}", call.call_id))
            log.info("Schedule %s: started %s", name, call.call_id)
        _write_state(state)
    return started


def run_forever(interval: float = 30.0) -> None:
    """Tick every ``interval`` seconds until stopped."""
    print(f"[neocompute] running schedules every {interval:g}s", flush=True)
    while True:
        try:
            for name, call_id in tick():
                print(f"[neocompute] started {name}: {call_id}", flush=True)
        except Exception as exc:
            print(f"[neocompute] tick failed: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(interval)


def cron_line() -> str:
    log_file = get_config().state_dir / "schedule.log"
    return f"* * * * * {shlex.quote(sys.executable)} -m neocompute schedule tick >> {shlex.quote(str(log_file))} 2>&1 {CRON_MARK}"


def _crontab() -> list[str]:
    result = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return result.stdout.splitlines() if result.returncode == 0 else []


def install_cron() -> str:
    """Add (or replace) the line in your crontab that ticks every minute. Returns the line."""
    line = cron_line()
    lines = [entry for entry in _crontab() if CRON_MARK not in entry] + [line]
    subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, check=True)
    return line


def uninstall_cron() -> bool:
    lines = _crontab()
    kept = [entry for entry in lines if CRON_MARK not in entry]
    if len(kept) == len(lines):
        return False
    subprocess.run(["crontab", "-"], input="\n".join(kept) + ("\n" if kept else ""), text=True, check=True)
    return True

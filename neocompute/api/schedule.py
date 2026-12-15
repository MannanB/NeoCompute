"""Schedules for deployed functions: ``@app.function(schedule=nc.Cron("0 6 * * *"))``.

A schedule takes effect once the app is deployed (``ncpt deploy``) and
something runs ``ncpt schedule tick`` regularly: your crontab (``ncpt schedule
install``), a long-running ``ncpt schedule run`` on a machine of yours, or the
same detached (``ncpt schedule run --detach``). What has run is recorded in the
home, so any of them, on any machine, picks up where another left off, and a
missed run is made up once (not once per missed slot).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

_NAMES = {
    3: {n: i for i, n in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)},
    4: {n: i for i, n in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])},
}
_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
_ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}


class Schedule:
    def next_after(self, when: datetime) -> datetime:
        raise NotImplementedError

    def describe(self) -> str:
        raise NotImplementedError


def _field(text: str, index: int) -> tuple[set[int], bool]:
    low, high = _RANGES[index]
    values: set[int] = set()
    for part in text.lower().split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = int(step_text)
            if step < 1:
                raise ValueError(f"Bad step in {text!r}")
        if part == "*":
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = _value(a, index), _value(b, index)
        else:
            start = _value(part, index)
            end = high if step > 1 else start
        if not (low <= start <= high and low <= end <= high and start <= end):
            raise ValueError(f"{text!r} is out of range {low}-{high}")
        values.update(range(start, end + 1, step))
    if index == 4 and 7 in values:  # 7 is Sunday too
        values.discard(7)
        values.add(0)
    return values, text == "*"


def _value(text: str, index: int) -> int:
    names = _NAMES.get(index, {})
    return names[text[:3]] if text[:3] in names else int(text)


class Cron(Schedule):
    """A cron expression: minute hour day-of-month month day-of-week, e.g. ``"*/15 9-17 * * mon-fri"``."""

    def __init__(self, cron_string: str, timezone: str = "UTC") -> None:
        expr = _ALIASES.get(cron_string.strip(), cron_string.strip())
        parts = expr.split()
        if len(parts) != 5:
            raise ValueError(f"A cron expression has 5 fields, not {len(parts)}: {cron_string!r}")
        self.cron_string = cron_string
        self.timezone = timezone
        fields = [_field(p, i) for i, p in enumerate(parts)]
        self._minutes, self._hours = fields[0][0], fields[1][0]
        (self._days, days_any), self._months, (self._weekdays, weekdays_any) = fields[2], fields[3][0], fields[4]
        self._days_any, self._weekdays_any = days_any, weekdays_any
        from zoneinfo import ZoneInfo

        self._zone = ZoneInfo(timezone)

    def __repr__(self) -> str:
        return f"Cron({self.cron_string!r}{'' if self.timezone == 'UTC' else f', timezone={self.timezone!r}'})"

    def describe(self) -> str:
        return f"cron {self.cron_string} ({self.timezone})"

    def _day_matches(self, day: datetime) -> bool:
        dom = day.day in self._days
        dow = (day.isoweekday() % 7) in self._weekdays
        if self._days_any:
            return dow
        if self._weekdays_any:
            return dom
        return dom or dow  # both restricted: either one, as cron does

    def next_after(self, when: datetime) -> datetime:
        local = when.astimezone(self._zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(366 * 24 * 60 * 5):  # gives up after five years of minutes
            if local.month not in self._months or not self._day_matches(local):
                local = (local + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if local.hour not in self._hours:
                local = (local + timedelta(hours=1)).replace(minute=0)
                continue
            if local.minute not in self._minutes:
                local += timedelta(minutes=1)
                continue
            return local.astimezone(timezone.utc)
        raise ValueError(f"{self.cron_string!r} never matches")


class Period(Schedule):
    """Every so often, counted from the last run (or the deploy): ``nc.Period(hours=6)``."""

    def __init__(self, *, days: float = 0, hours: float = 0, minutes: float = 0, seconds: float = 0, weeks: float = 0) -> None:
        self.delta = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
        if self.delta.total_seconds() < 60:
            raise ValueError("A Period must be at least a minute")

    def __repr__(self) -> str:
        return f"Period({self.delta})"

    def describe(self) -> str:
        return f"every {self.delta}"

    def next_after(self, when: datetime) -> datetime:
        return when + self.delta


def coerce(value: Any) -> Schedule | None:
    if value is None or isinstance(value, Schedule):
        return value
    if isinstance(value, str):
        return Cron(value)
    raise TypeError(f"schedule= takes nc.Cron or nc.Period, not {value!r}")

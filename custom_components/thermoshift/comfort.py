"""Comfort windows from a Home Assistant ``schedule`` (pure).

``schedule.get_schedule`` returns a weekly layout per entity::

    {"monday": [{"from": time(7, 0), "to": time(22, 0)}], "tuesday": [], ...}

Values are ``datetime.time`` objects; "until midnight" is ``time.max``
(HA stores ``24:00`` that way). Strings (``"07:00:00"``, ``"24:00:00"``)
are accepted too, and an end of ``00:00`` also means midnight.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from .planner import Window

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


_END_OF_DAY = time(23, 59, 59)


def _parse_time(value: Any) -> time | None:
    """Return a time, or None for end-of-day (24:00 / time.max)."""
    if isinstance(value, time):
        moment = value
    else:
        text = str(value)
        if text.startswith("24:"):
            return None
        moment = time.fromisoformat(text)
    if moment >= _END_OF_DAY:
        return None
    return moment.replace(tzinfo=None)


def _at(day: date, moment: time | None, tz: tzinfo) -> datetime:
    if moment is None:
        nxt = day + timedelta(days=1)
        return datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).astimezone(UTC)
    return datetime.combine(day, moment, tzinfo=tz).astimezone(UTC)


def comfort_windows(
    weekly: Mapping[str, Sequence[Mapping[str, Any]]],
    tz: tzinfo,
    first_day: date,
    days: int,
) -> list[Window]:
    """Concrete comfort windows for ``days`` whole local days from ``first_day``."""
    windows: list[Window] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        for block in weekly.get(WEEKDAYS[day.weekday()], ()) or ():
            try:
                start_time = _parse_time(block.get("from"))
                end_time = _parse_time(block.get("to"))
            except (AttributeError, TypeError, ValueError):
                continue
            if start_time is None:
                continue
            if end_time is not None and end_time <= start_time:
                end_time = None  # "until midnight"
            start, end = _at(day, start_time, tz), _at(day, end_time, tz)
            if end > start:
                windows.append(Window(start, end))
    return sorted(windows, key=lambda w: w.start)

"""The activity record: what Thermoshift set, or would have set (pure, no HA imports).

One ``Adjustment`` per setpoint change (or, in observe-only mode, per change
of what the plan asks for). The entries are the detail and are capped; the
per-day counts and the minutes per day that the plan was in a peak are kept
separately for a few weeks, so the daily summary stays right however many
entries there are. Entities, the logbook and the dashboard card read it; the
runtime fills it and persists it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

MAX_ENTRIES = 1000
KEEP_DAYS = 35
SUMMARY_DAYS = 30
STATUS_RESTORE = "restore"
_RESTORE_STATUSES = frozenset({"disabled", "paused"})


def activity_status(status: str) -> str:
    """Status label for the record: disabling and pausing both put the setpoint back.

    Others are the zone statuses: setback, recovery, preheat, normal (the
    step back to the schedule), fallback and excluded.
    """
    return STATUS_RESTORE if status in _RESTORE_STATUSES else status


def _finite(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not finite")
    return number


@dataclass(frozen=True)
class Adjustment:
    time: datetime  # aware UTC
    zone: str  # climate entity id
    status: str  # setback, recovery, preheat, normal, fallback, excluded or restore
    previous: float | None
    value: float
    observed: bool = False  # True: what the plan asked for, nothing was set

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time.isoformat(),
            "zone": self.zone,
            "status": self.status,
            "previous": self.previous,
            "value": self.value,
            "observed": self.observed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Adjustment:
        time_ = datetime.fromisoformat(data["time"])
        if time_.tzinfo is None:
            raise ValueError("naive time")
        previous = data.get("previous")
        return cls(
            time=time_,
            zone=str(data["zone"]),
            status=str(data["status"]),
            previous=_finite(previous) if previous is not None else None,
            value=_finite(data["value"]),
            observed=data.get("observed") is True,
        )


class ActivityLog:
    def __init__(self) -> None:
        self.entries: list[Adjustment] = []
        # Per local date (ISO): counts and minutes in a peak. Kept apart from
        # the capped entries.
        self.counts: dict[str, dict[str, int]] = {}
        self.peak_minutes: dict[str, float] = {}

    def add(self, adjustment: Adjustment, tz: tzinfo) -> None:
        self.entries.append(adjustment)
        del self.entries[:-MAX_ENTRIES]
        day = self.counts.setdefault(adjustment.time.astimezone(tz).date().isoformat(), {"real": 0, "observed": 0})
        day["observed" if adjustment.observed else "real"] += 1

    def add_peak_minutes(self, day: date, minutes: float) -> None:
        key = day.isoformat()
        self.peak_minutes[key] = self.peak_minutes.get(key, 0.0) + minutes

    def add_peak_span(self, start: datetime, end: datetime, tz: tzinfo) -> None:
        """Time between two moments, split at local midnight (real elapsed time, also on DST days)."""
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        while start < end:
            local = start.astimezone(tz)
            midnight = datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)
            stop = min(end, midnight)
            self.add_peak_minutes(local.date(), (stop - start).total_seconds() / 60)
            start = stop

    def prune(self, now: datetime, tz: tzinfo) -> None:
        cutoff = now.astimezone(tz).date() - timedelta(days=KEEP_DAYS)
        self.entries = [e for e in self.entries if e.time.astimezone(tz).date() >= cutoff]
        self.counts = {k: v for k, v in self.counts.items() if k >= cutoff.isoformat()}
        self.peak_minutes = {k: v for k, v in self.peak_minutes.items() if k >= cutoff.isoformat()}

    def today(self, now: datetime, tz: tzinfo) -> list[dict[str, Any]]:
        day = now.astimezone(tz).date()
        return [e.to_dict() for e in self.entries if e.time.astimezone(tz).date() == day]

    def count_today(self, now: datetime, tz: tzinfo) -> int:
        """Real and observed adjustments today."""
        counts = self.counts.get(now.astimezone(tz).date().isoformat(), {})
        return counts.get("real", 0) + counts.get("observed", 0)

    def days(self, now: datetime, tz: tzinfo, count: int = SUMMARY_DAYS) -> list[dict[str, Any]]:
        """The last ``count`` local days, oldest first (every day, also empty ones)."""
        today = now.astimezone(tz).date()
        result = []
        for back in range(count - 1, -1, -1):
            key = (today - timedelta(days=back)).isoformat()
            counts = self.counts.get(key, {})
            result.append({
                "date": key,
                "adjustments": counts.get("real", 0),
                "observed_adjustments": counts.get("observed", 0),
                "peak_minutes": round(self.peak_minutes.get(key, 0.0)),
            })
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": [e.to_dict() for e in self.entries],
            "counts": {k: dict(v) for k, v in self.counts.items()},
            "peak_minutes": dict(self.peak_minutes),
        }

    @classmethod
    def from_dict(cls, data: Any) -> ActivityLog:
        """Tolerant: a corrupt item is skipped, never fatal."""
        log = cls()
        if not isinstance(data, dict):
            return log
        entries = data.get("entries")
        for raw in entries if isinstance(entries, list) else []:
            try:
                log.entries.append(Adjustment.from_dict(raw))
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
        del log.entries[:-MAX_ENTRIES]
        counts = data.get("counts")
        for key, value in counts.items() if isinstance(counts, dict) else []:
            try:
                date.fromisoformat(str(key))
                log.counts[str(key)] = {"real": max(0, int(value["real"])), "observed": max(0, int(value["observed"]))}
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
        peaks = data.get("peak_minutes")
        for key, value in peaks.items() if isinstance(peaks, dict) else []:
            try:
                date.fromisoformat(str(key))
                log.peak_minutes[str(key)] = _finite(value)
            except (TypeError, ValueError):
                continue
        return log

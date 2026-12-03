"""(De)serialisation of planner decisions for HA's ``Store`` (pure)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from .planner import DayDecision, DayDecisions, Window


def _windows(windows: tuple[Window, ...]) -> list[list[str]]:
    return [[w.start.isoformat(), w.end.isoformat()] for w in windows]


def _parse_windows(raw: Any) -> tuple[Window, ...]:
    return tuple(
        Window(datetime.fromisoformat(start), datetime.fromisoformat(end)) for start, end in raw or []
    )


def serialize_days(days: DayDecisions) -> dict[str, Any]:
    return {
        day.isoformat(): {
            "peaks": _windows(decision.peaks),
            "preheats": _windows(decision.preheats),
            "complete": decision.complete,
        }
        for day, decision in days.items()
    }


def deserialize_days(raw: Mapping[str, Any] | None) -> dict[date, DayDecision]:
    """Parse stored decisions; anything malformed is dropped, never trusted."""
    days: dict[date, DayDecision] = {}
    for key, value in (raw or {}).items():
        try:
            days[date.fromisoformat(key)] = DayDecision(
                peaks=_parse_windows(value.get("peaks")),
                preheats=_parse_windows(value.get("preheats")),
                complete=bool(value.get("complete", False)),
            )
        except (AttributeError, TypeError, ValueError):
            continue
    return days

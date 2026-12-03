"""Helpers for price-source tests."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from custom_components.thermoshift.price_source import PriceSlot, RawState

FIXTURES = Path(__file__).parent / "fixtures" / "price_states"
AMS = ZoneInfo("Europe/Amsterdam")


def load_state(name: str) -> RawState:
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return RawState.from_dict(data)


def local_day_slots(year: int, month: int, day: int, minutes: int = 60) -> list[PriceSlot]:
    """Consecutive slots covering one Amsterdam calendar day (23/24/25 h).

    Built in UTC so the DST switch is handled correctly.
    """
    start = datetime(year, month, day, tzinfo=AMS)
    end = start + timedelta(days=1)  # wall-clock: next local midnight
    start_utc, end_utc = start.astimezone(ZoneInfo("UTC")), end.astimezone(ZoneInfo("UTC"))
    step = timedelta(minutes=minutes)
    slots, t, i = [], start_utc, 0
    while t < end_utc:
        slots.append(PriceSlot(t, t + step, 0.20 + 0.01 * i))
        t += step
        i += 1
    return slots

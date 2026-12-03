"""Helpers for planner tests."""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.thermoshift.planner import PlanRequest, Window
from custom_components.thermoshift.price_source import PriceSlot

AMS = ZoneInfo("Europe/Amsterdam")
Q = timedelta(minutes=15)


def day_bounds(year: int, month: int, day: int) -> tuple[datetime, datetime]:
    """UTC start/end of an Amsterdam calendar day (23/24/25 h)."""
    start = datetime(year, month, day, tzinfo=AMS)
    end = start + timedelta(days=1)  # wall-clock next midnight
    return start.astimezone(UTC), end.astimezone(UTC)


def quarter_slots(start: datetime, prices: Sequence[float]) -> list[PriceSlot]:
    return [PriceSlot(start + i * Q, start + (i + 1) * Q, p) for i, p in enumerate(prices)]


def hourly_day(year: int, month: int, day: int, hourly: Sequence[float]) -> list[PriceSlot]:
    """A local day from hourly prices (len must match the day's hours)."""
    start, end = day_bounds(year, month, day)
    hours = int((end - start) / timedelta(hours=1))
    assert len(hourly) == hours, f"day has {hours} hours"
    return quarter_slots(start, [p for p in hourly for _ in range(4)])


def random_days(rng: random.Random, first: tuple[int, int, int], days: int) -> list[PriceSlot]:
    start, _ = day_bounds(*first)
    _, end = day_bounds(*(datetime(*first) + timedelta(days=days - 1)).timetuple()[:3])
    count = int((end - start) / Q)
    # Mix of hourly-constant and quarter-hour prices, with occasional ties.
    prices, i = [], 0
    while i < count:
        if rng.random() < 0.5:
            p = round(rng.uniform(-0.05, 1.3), rng.choice([2, 4]))
            prices.extend([p] * min(4, count - i))
            i += 4
        else:
            prices.append(round(rng.uniform(-0.05, 1.3), 2))
            i += 1
    return quarter_slots(start, prices[:count])


def request(prices, now: datetime | None = None, comfort: list[Window] | None = None) -> PlanRequest:
    return PlanRequest(
        prices=prices,
        tz=AMS,
        now=now or (prices[0].start if prices else datetime(2026, 12, 3, tzinfo=UTC)),
        comfort_windows=comfort,
    )


def local(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=AMS).astimezone(UTC)

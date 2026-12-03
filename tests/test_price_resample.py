"""Resampling to the 15-minute grid, including DST days."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.thermoshift.price_source import (
    INVALID_PRICE_DATA,
    PriceSlot,
    PriceSourceError,
    resample,
)

from .price_helpers import local_day_slots

T0 = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)


def _slot(minute: int, length: int, price: float) -> PriceSlot:
    start = T0 + timedelta(minutes=minute)
    return PriceSlot(start, start + timedelta(minutes=length), price)


def test_hourly_slot_becomes_four_quarters() -> None:
    cells = resample([_slot(0, 60, 0.4)])
    assert len(cells) == 4
    assert all(c.price == 0.4 and c.minutes == 15 for c in cells)
    assert cells[0].start == T0 and cells[-1].end == T0 + timedelta(hours=1)


def test_quarter_hour_slots_are_unchanged() -> None:
    source = [_slot(15 * i, 15, 0.1 * i) for i in range(8)]
    assert resample(source) == source


def test_short_slots_are_time_weighted() -> None:
    cells = resample([_slot(0, 5, 0.30), _slot(5, 10, 0.60)])
    assert len(cells) == 1
    assert cells[0].price == pytest.approx((0.30 * 5 + 0.60 * 10) / 15)


def test_gap_stays_a_gap() -> None:
    cells = resample([_slot(0, 60, 0.4), _slot(120, 60, 0.5)])
    assert len(cells) == 8
    assert T0 + timedelta(minutes=60) not in {c.start for c in cells}


def test_partially_covered_cells_are_dropped() -> None:
    cells = resample([_slot(5, 60, 0.4)])  # 00:05-01:05 covers 3 full cells
    assert [c.start for c in cells] == [T0 + timedelta(minutes=m) for m in (15, 30, 45)]


def test_duplicates_are_ignored_and_order_does_not_matter() -> None:
    a, b = _slot(0, 60, 0.4), _slot(60, 60, 0.5)
    assert resample([b, a, a]) == resample([a, b])


def test_partial_overlap_is_an_error() -> None:
    with pytest.raises(PriceSourceError) as err:
        resample([_slot(0, 60, 0.4), _slot(30, 60, 0.5)])
    assert err.value.code == INVALID_PRICE_DATA


@pytest.mark.parametrize(
    ("day", "hours"),
    [((2026, 3, 29), 23), ((2026, 10, 25), 25), ((2026, 12, 3), 24)],
)
@pytest.mark.parametrize("minutes", [60, 15])
def test_dst_days(day: tuple[int, int, int], hours: int, minutes: int) -> None:
    source = local_day_slots(*day, minutes=minutes)
    assert len(source) == hours * 60 // minutes
    cells = resample(source)
    assert len(cells) == hours * 4
    assert all(b.start == a.end for a, b in zip(cells, cells[1:]))


def test_missing_tomorrow_is_fine() -> None:
    """Only today's prices: resample just what is there."""
    cells = resample(local_day_slots(2026, 12, 3))
    assert cells[-1].end - cells[0].start == timedelta(hours=24)

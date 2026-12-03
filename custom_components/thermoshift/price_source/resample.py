"""Resample price slots of any length onto a fixed 15-minute UTC grid.

* A 60-min slot becomes four 15-min cells with the same price.
* Shorter slots (e.g. 5 min) are averaged, weighted by time.
* Only fully covered cells are returned, so a gap in the source stays a gap.
* Identical duplicate slots are dropped; partial overlaps are an error.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from .errors import INVALID_PRICE_DATA, PriceSourceError
from .models import PriceSlot

STEP = timedelta(minutes=15)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _floor(moment: datetime, step: timedelta) -> datetime:
    return moment - (moment - _EPOCH) % step


def resample(slots: Iterable[PriceSlot], step: timedelta = STEP) -> list[PriceSlot]:
    unique = sorted(set(slots), key=lambda slot: (slot.start, slot.end))
    for previous, current in zip(unique, unique[1:]):
        if current.start < previous.end:
            raise PriceSourceError(
                INVALID_PRICE_DATA,
                f"overlapping price slots at {current.start.isoformat()}",
            )

    # cell start -> [(price, seconds of overlap), ...]
    parts: dict[datetime, list[tuple[float, float]]] = {}
    for slot in unique:
        cell = _floor(slot.start, step)
        while cell < slot.end:
            overlap = (min(cell + step, slot.end) - max(cell, slot.start)).total_seconds()
            parts.setdefault(cell, []).append((slot.price, overlap))
            cell += step

    full = step.total_seconds()
    cells = []
    for cell, contributions in sorted(parts.items()):
        if abs(sum(seconds for _, seconds in contributions) - full) > 1e-6:
            continue  # not fully covered
        if len(contributions) == 1:
            price = contributions[0][0]  # keep the exact source price
        else:
            price = sum(p * s for p, s in contributions) / full
        cells.append(PriceSlot(cell, cell + step, price))
    return cells

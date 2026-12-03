"""Adapter for the ``dynamic_energy_prices`` custom integration.

Format (attribute ``hourly_prices`` on the current-price sensor)::

    {"start": "00:00", "end": "01:00",
     "start_iso": "2026-12-02T00:00:00+01:00",
     "end_iso": "2026-12-02T01:00:00+01:00", "price": 0.34794}
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..errors import INVALID_PRICE_DATA, PriceSourceError
from ..models import PriceSlot, StateLike
from ..parsing import to_price, to_utc
from ..units import factor_to_eur_per_kwh

NAME = "dynamic_energy_prices"
ATTRIBUTE = "hourly_prices"
_REQUIRED_KEYS = ("start_iso", "end_iso", "price")
_SAMPLE = 10


class DynamicEnergyPricesAdapter:
    name = NAME

    def matches(self, state: StateLike) -> bool:
        items = state.attributes.get(ATTRIBUTE)
        if not isinstance(items, list):
            return False
        sample = [item for item in items[:_SAMPLE] if isinstance(item, Mapping)]
        return bool(sample) and all(
            all(key in item for key in _REQUIRED_KEYS) for item in sample
        )

    def read(self, state: StateLike) -> list[PriceSlot]:
        factor = factor_to_eur_per_kwh(state.attributes.get("unit_of_measurement"))
        slots = []
        for item in state.attributes[ATTRIBUTE]:
            slot = _to_slot(item, factor)
            if slot is not None:
                slots.append(slot)
        return sorted(slots, key=lambda slot: slot.start)

    def resolve(self, state: StateLike) -> DynamicEnergyPricesAdapter:
        return self

    def to_config(self) -> dict[str, Any]:
        return {"adapter": NAME}


def _to_slot(item: Any, factor: float) -> PriceSlot | None:
    if not isinstance(item, Mapping):
        raise PriceSourceError(INVALID_PRICE_DATA, f"not a price entry: {item!r}")
    try:
        start, end, price = (item[key] for key in _REQUIRED_KEYS)
    except KeyError as err:
        raise PriceSourceError(INVALID_PRICE_DATA, f"missing key {err}") from err
    if start is None or end is None or price is None:
        return None  # not published yet: a gap
    slot = PriceSlot(to_utc(start), to_utc(end), to_price(price) * factor)
    if slot.end <= slot.start:
        raise PriceSourceError(INVALID_PRICE_DATA, f"slot ends before it starts: {item!r}")
    return slot

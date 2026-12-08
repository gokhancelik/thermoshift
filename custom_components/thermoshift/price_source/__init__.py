"""Bring-your-own price sensor: detect its format and read it as 15-min slots.

Pure logic: no Home Assistant imports. The planner only ever sees
``list[PriceSlot]``, never the source entity.

Typical use:

* config flow: ``detection = detect(state)``; show the preview; store
  ``detection.config``;
* runtime: ``adapter = build_adapter(config, hass_tz)`` once, then
  ``read_slots(adapter, state)`` on every state change. Catch
  ``sensor_unavailable`` as transient.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .adapters import (
    DEFAULT_ADAPTERS,
    DynamicEnergyPricesAdapter,
    GenericListAdapter,
    build_adapter,
)
from .errors import (
    CURRENT_PRICE_ONLY,
    INVALID_PRICE_DATA,
    NO_PRICE_LIST,
    SENSOR_UNAVAILABLE,
    UNAVAILABLE_STATES,
    UNSUPPORTED_UNIT,
    PriceSourceError,
)
from .models import PriceAdapter, PriceSlot, RawState, StateLike
from .parsing import try_parse_number
from .resample import STEP, resample


def is_unavailable(state: StateLike | None) -> bool:
    return state is None or state.state in UNAVAILABLE_STATES


@dataclass(frozen=True)
class Detection:
    """Result of auto-detecting a price sensor, with data for the flow preview."""

    adapter: PriceAdapter  # resolved: nothing left to guess at runtime
    slots: list[PriceSlot]  # resampled to 15 min

    @property
    def config(self) -> dict[str, Any]:
        return self.adapter.to_config()

    @property
    def slot_count(self) -> int:
        return len(self.slots)

    @property
    def first_start(self) -> datetime:
        return self.slots[0].start

    @property
    def last_end(self) -> datetime:
        return self.slots[-1].end

    @property
    def min_price(self) -> float:
        return min(slot.price for slot in self.slots)

    @property
    def max_price(self) -> float:
        return max(slot.price for slot in self.slots)

    def future_slot_count(self, now: datetime) -> int:
        """Slots that end after ``now``. Zero means the data is stale."""
        return sum(1 for slot in self.slots if slot.end > now)


def read_slots(adapter: PriceAdapter, state: StateLike | None) -> list[PriceSlot]:
    """Read a state with a known adapter and resample it to 15 minutes."""
    if is_unavailable(state):
        raise PriceSourceError(SENSOR_UNAVAILABLE, "price sensor is unavailable")
    try:
        slots = resample(adapter.read(state))
    except PriceSourceError:
        raise
    except Exception as err:  # any sensor can hold anything: never break the caller
        raise PriceSourceError(
            INVALID_PRICE_DATA, f"could not read the price list ({type(err).__name__})"
        ) from err
    if not slots:
        raise PriceSourceError(INVALID_PRICE_DATA, "no complete 15-minute price slots")
    return slots


def detect(
    state: StateLike | None, adapters: Sequence[PriceAdapter] = DEFAULT_ADAPTERS
) -> Detection:
    """Find the first adapter that understands ``state`` and read it.

    Raises ``PriceSourceError`` with a code the config flow can show:
    ``sensor_unavailable``, ``current_price_only`` (a price but no forecast
    list), ``no_price_list``, ``unsupported_unit`` or ``invalid_price_data``.
    """
    if state is None:
        raise PriceSourceError(SENSOR_UNAVAILABLE, "price sensor not found")
    for adapter in adapters:
        if adapter.matches(state):
            resolved = adapter.resolve(state)
            return Detection(resolved, read_slots(resolved, state))
    if is_unavailable(state):
        raise PriceSourceError(SENSOR_UNAVAILABLE, "price sensor is unavailable")
    if try_parse_number(state.state) is not None:
        raise PriceSourceError(
            CURRENT_PRICE_ONLY,
            "the sensor has only the current price; planning needs a list of future prices",
        )
    raise PriceSourceError(NO_PRICE_LIST, "no list of prices found on this sensor")


__all__ = [
    "CURRENT_PRICE_ONLY",
    "DEFAULT_ADAPTERS",
    "INVALID_PRICE_DATA",
    "NO_PRICE_LIST",
    "SENSOR_UNAVAILABLE",
    "STEP",
    "UNSUPPORTED_UNIT",
    "Detection",
    "DynamicEnergyPricesAdapter",
    "GenericListAdapter",
    "PriceAdapter",
    "PriceSlot",
    "PriceSourceError",
    "RawState",
    "StateLike",
    "build_adapter",
    "detect",
    "is_unavailable",
    "read_slots",
    "resample",
]

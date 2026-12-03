"""Generic adapter: attributes holding lists of dicts with a start and a price.

Covers Tibber templates, custom REST sensors, split ``today`` / ``tomorrow``
attributes and most other price sources. Every setting is optional; what is
not given is auto-detected:

* ``attributes``: attribute names holding price lists. Auto mode reads
  **every** matching attribute (e.g. ``raw_today`` + ``raw_tomorrow``) and
  merges them; identical duplicates are dropped by the resampler.
* ``start_key`` / ``end_key`` / ``price_key``: keys inside each item.
* ``slot_minutes``: fixed slot length for items without an end. If not set,
  each item ends where the next one starts (capped, so a hole in the data is
  not stretched over); the last item uses the shortest gap seen (60 min for a
  single item).
* ``unit``: overrides ``unit_of_measurement`` (for sensors that lack one).
* ``naive_tz``: time zone for date/times without an offset. Without it such
  values are rejected rather than guessed. Note that naive times are
  ambiguous on the autumn DST day; sources with offsets are preferred.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Any

from ..errors import INVALID_PRICE_DATA, NO_PRICE_LIST, PriceSourceError
from ..models import PriceSlot, StateLike
from ..parsing import to_price, to_utc, try_parse_datetime, try_parse_number
from ..units import factor_to_eur_per_kwh

NAME = "generic_list"

START_KEYS = (
    "start_iso", "start", "startsAt", "starts_at", "start_time", "startTime",
    "from", "time", "datetime",
)
END_KEYS = ("end_iso", "end", "endsAt", "ends_at", "end_time", "endTime", "till", "to")
PRICE_KEYS = ("price", "total", "value", "total_price", "price_eur_kwh", "amount")

DEFAULT_SLOT = timedelta(minutes=60)
_SAMPLE = 10  # items inspected when guessing keys


@dataclass(frozen=True, slots=True)
class ListLayout:
    """Where one price list is and how its items are keyed."""

    attribute: str
    start_key: str
    price_key: str
    end_key: str | None


def _is_datetime(value: Any) -> bool:
    return try_parse_datetime(value) is not None


def _is_number(value: Any) -> bool:
    return try_parse_number(value) is not None


def _pick_key(
    items: Sequence[Mapping[str, Any]], keys: Sequence[str], test: Callable[[Any], bool]
) -> str | None:
    """First key (in priority order) that holds a valid value in the sample.

    ``None`` values mean "not known yet", not "wrong key": a key qualifies when
    it is present in most items and most non-null values pass ``test``. A
    stray malformed value then surfaces as ``invalid_price_data`` on read,
    instead of hiding the whole list.
    """
    for key in keys:
        values = [item[key] for item in items if key in item]
        known = [value for value in values if value is not None]
        valid = sum(1 for value in known if test(value))
        if valid and 2 * len(values) >= len(items) and 2 * valid > len(known):
            return key
    return None


def _guess_layout(name: str, value: Any) -> ListLayout | None:
    if not isinstance(value, list):
        return None
    sample = [item for item in value[:_SAMPLE] if isinstance(item, Mapping)]
    if not sample:
        return None
    start_key = _pick_key(sample, START_KEYS, _is_datetime)
    price_key = _pick_key(sample, PRICE_KEYS, _is_number)
    if start_key is None or price_key is None:
        return None
    end_key = _pick_key(sample, END_KEYS, _is_datetime)
    return ListLayout(name, start_key, price_key, end_key)


def find_layouts(attributes: Mapping[str, Any]) -> list[ListLayout]:
    """Every attribute that looks like a price list, in attribute order."""
    layouts = []
    for name, value in attributes.items():
        layout = _guess_layout(name, value)
        if layout is not None:
            layouts.append(layout)
    return layouts


@dataclass(frozen=True)
class GenericListAdapter:
    attributes: tuple[str, ...] | None = None
    start_key: str | None = None
    end_key: str | None = None
    price_key: str | None = None
    slot_minutes: int | None = None
    unit: str | None = None
    naive_tz: tzinfo | None = None

    name = NAME

    # --- layout ---------------------------------------------------------------

    def _layouts(self, state: StateLike) -> list[ListLayout]:
        if self.attributes is None:
            guessed = find_layouts(state.attributes)
        else:
            guessed = []
            for name in self.attributes:
                value = state.attributes.get(name)
                layout = _guess_layout(name, value)
                if layout is None and isinstance(value, list) and self.start_key and self.price_key:
                    # Keys given explicitly although guessing fails
                    # (e.g. non-standard key names, or a list that is all null).
                    layout = ListLayout(name, self.start_key, self.price_key, self.end_key)
                if layout is not None:
                    guessed.append(layout)
        return [
            ListLayout(
                layout.attribute,
                self.start_key or layout.start_key,
                self.price_key or layout.price_key,
                self.end_key or layout.end_key,
            )
            for layout in guessed
        ]

    def matches(self, state: StateLike) -> bool:
        return bool(self._layouts(state))

    def resolve(self, state: StateLike) -> GenericListAdapter:
        """Fix the attributes, and the keys when all lists use the same ones."""
        layouts = self._layouts(state)
        if not layouts:
            return self

        def common(values: set[str | None]) -> str | None:
            return values.pop() if len(values) == 1 else None

        return GenericListAdapter(
            attributes=tuple(layout.attribute for layout in layouts),
            start_key=self.start_key or common({l.start_key for l in layouts}),
            end_key=self.end_key or common({l.end_key for l in layouts}),
            price_key=self.price_key or common({l.price_key for l in layouts}),
            slot_minutes=self.slot_minutes,
            unit=self.unit,
            naive_tz=self.naive_tz,
        )

    def to_config(self) -> dict[str, Any]:
        """Serialisable settings (``naive_tz`` comes from HA at runtime)."""
        return {
            "adapter": NAME,
            "attributes": list(self.attributes) if self.attributes is not None else None,
            "start_key": self.start_key,
            "end_key": self.end_key,
            "price_key": self.price_key,
            "slot_minutes": self.slot_minutes,
            "unit": self.unit,
        }

    # --- reading ----------------------------------------------------------------

    def read(self, state: StateLike) -> list[PriceSlot]:
        layouts = self._layouts(state)
        if not layouts:
            raise PriceSourceError(NO_PRICE_LIST, "no list of prices found")
        factor = factor_to_eur_per_kwh(
            self.unit or state.attributes.get("unit_of_measurement")
        )
        rows: list[tuple[datetime, datetime | None, float]] = []
        for layout in layouts:
            rows.extend(self._rows(state.attributes[layout.attribute], layout, factor))
        return self._to_slots(rows)

    def _rows(
        self, items: Sequence[Any], layout: ListLayout, factor: float
    ) -> list[tuple[datetime, datetime | None, float]]:
        rows = []
        for item in items:
            if not isinstance(item, Mapping):
                raise PriceSourceError(INVALID_PRICE_DATA, f"not a price entry: {item!r}")
            raw_start = item.get(layout.start_key)
            raw_price = item.get(layout.price_key)
            if raw_start is None or raw_price is None:
                continue  # not published yet: a gap
            raw_end = item.get(layout.end_key) if layout.end_key else None
            rows.append(
                (
                    to_utc(raw_start, self.naive_tz),
                    to_utc(raw_end, self.naive_tz) if raw_end is not None else None,
                    to_price(raw_price) * factor,
                )
            )
        return rows

    def _to_slots(
        self, rows: list[tuple[datetime, datetime | None, float]]
    ) -> list[PriceSlot]:
        rows.sort(key=lambda row: row[0])
        starts = sorted({row[0] for row in rows})
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        fixed = timedelta(minutes=self.slot_minutes) if self.slot_minutes else None
        fallback = fixed or (min(gaps) if gaps else DEFAULT_SLOT)
        # An item may stretch to the next start, but never across a hole.
        max_stretch = max(fallback, DEFAULT_SLOT)
        next_start = dict(zip(starts, starts[1:]))

        slots = []
        for start, end, price in rows:
            if end is None:
                following = next_start.get(start)
                if fixed is None and following is not None and following - start <= max_stretch:
                    end = following
                else:
                    end = start + fallback
            if end <= start:
                raise PriceSourceError(INVALID_PRICE_DATA, f"slot ends before it starts at {start}")
            slots.append(PriceSlot(start, end, price))
        return slots

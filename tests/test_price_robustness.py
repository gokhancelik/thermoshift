"""Edge cases from review: nulls, mixed slot lengths, split attributes,
DST-ambiguous naive times, stale data, and resolve/config round-trips."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.thermoshift.price_source import (
    INVALID_PRICE_DATA,
    NO_PRICE_LIST,
    SENSOR_UNAVAILABLE,
    GenericListAdapter,
    PriceSlot,
    PriceSourceError,
    RawState,
    build_adapter,
    detect,
    read_slots,
    resample,
)

from .price_helpers import AMS, load_state

DAY = datetime(2026, 12, 3, tzinfo=AMS)


def _hourly(day: datetime, hours: int = 24, *, key: str = "start", price_key: str = "price",
            price: Any = None, end: bool = False) -> list[dict[str, Any]]:
    items = []
    for h in range(hours):
        s = day + timedelta(hours=h)
        item = {key: s.isoformat(), price_key: 0.20 + 0.01 * h if price is None else price}
        if end:
            item["end"] = (s + timedelta(hours=1)).isoformat()
        items.append(item)
    return items


def _state(**attributes: Any) -> RawState:
    return RawState("sensor.p", "0.3", {"unit_of_measurement": "EUR/kWh", **attributes})


# --- null prices ------------------------------------------------------------------


def test_null_prices_become_gaps() -> None:
    items = _hourly(DAY)
    for item in items[20:]:
        item["price"] = None  # not published yet
    detection = detect(_state(prices=items))
    assert detection.slot_count == 20 * 4


def test_null_first_price_does_not_pick_another_key() -> None:
    items = _hourly(DAY)
    for item in items:
        item["value"] = 7  # decoy numeric key
    items[0]["price"] = None
    detection = detect(_state(prices=items))
    assert detection.config["price_key"] == "price"
    assert detection.max_price < 1


def test_null_prices_in_dynamic_energy_prices_format() -> None:
    state = load_state("dynamic_energy_prices_essent.json")
    items = [dict(item) for item in state.attributes["hourly_prices"]]
    items[-1]["price"] = None
    patched = RawState(state.entity_id, state.state, {**state.attributes, "hourly_prices": items})
    assert detect(patched).slot_count == 71 * 4


def test_malformed_price_still_fails() -> None:
    items = _hourly(DAY)
    items[5]["price"] = "n/a"
    with pytest.raises(PriceSourceError) as err:
        detect(_state(prices=items))
    assert err.value.code == INVALID_PRICE_DATA


def test_all_null_prices_give_no_slots() -> None:
    adapter = GenericListAdapter(attributes=("prices",), start_key="start", price_key="price")
    all_null = [{"start": item["start"], "price": None} for item in _hourly(DAY)]
    with pytest.raises(PriceSourceError) as err:
        read_slots(adapter, _state(prices=all_null))
    assert err.value.code == INVALID_PRICE_DATA


# --- mixed slot lengths -------------------------------------------------------------


def test_mixed_hourly_and_quarter_hour_without_end() -> None:
    today = _hourly(DAY)
    tomorrow = [
        {"start": (DAY + timedelta(days=1, minutes=15 * i)).isoformat(), "price": 0.3}
        for i in range(96)
    ]
    detection = detect(_state(prices=today + tomorrow))
    assert detection.slot_count == 2 * 96
    assert all(b.start == a.end for a, b in zip(detection.slots, detection.slots[1:]))


def test_hole_in_data_is_not_stretched_over() -> None:
    items = _hourly(DAY)
    del items[10:13]  # 3-hour hole
    detection = detect(_state(prices=items))
    assert detection.slot_count == 21 * 4


def test_fixed_slot_minutes_wins_over_next_start() -> None:
    adapter = GenericListAdapter(slot_minutes=15)
    assert len(read_slots(adapter, _state(prices=_hourly(DAY)))) == 24


# --- split attributes -------------------------------------------------------------


def test_nordpool_style_today_and_tomorrow_are_merged() -> None:
    state = RawState(
        "sensor.np",
        "0.3",
        {
            "unit_of_measurement": "EUR/kWh",
            "raw_today": _hourly(DAY, end=True, price_key="value"),
            "raw_tomorrow": _hourly(DAY + timedelta(days=1), end=True, price_key="value"),
        },
    )
    detection = detect(state)
    assert detection.slot_count == 48 * 4
    assert detection.config["attributes"] == ["raw_today", "raw_tomorrow"]


def test_entsoe_style_combined_plus_split_duplicates_are_dropped() -> None:
    today = _hourly(DAY, key="time")
    tomorrow = _hourly(DAY + timedelta(days=1), key="time")
    state = _state(prices=today + tomorrow, prices_today=today, prices_tomorrow=tomorrow)
    assert detect(state).slot_count == 48 * 4


def test_empty_tomorrow_attribute_is_ignored() -> None:
    state = _state(raw_today=_hourly(DAY, end=True), raw_tomorrow=[])
    assert detect(state).slot_count == 96


# --- naive times on the DST fall-back day --------------------------------------------


def test_naive_times_on_fall_back_day_fail_loudly() -> None:
    """02:00 occurs twice on 2026-10-25; naive data cannot say which. Never guess."""
    items = [
        {"start": f"2026-10-25T{h:02d}:00:00", "price": 0.1 * (i + 1)}
        for i, h in enumerate([0, 1, 2, 2, 3, 4])
    ]
    with pytest.raises(PriceSourceError) as err:
        read_slots(GenericListAdapter(naive_tz=AMS), _state(prices=items))
    assert err.value.code == INVALID_PRICE_DATA


# --- stale data, date-only strings -----------------------------------------------------


def test_only_past_slots_are_reported_as_stale() -> None:
    detection = detect(_state(prices=_hourly(DAY)))
    assert detection.future_slot_count(DAY + timedelta(hours=23, minutes=30)) == 2
    assert detection.future_slot_count(DAY + timedelta(days=2)) == 0


def test_date_only_strings_are_not_slot_starts() -> None:
    state = _state(days=[{"time": "2026-12-03", "price": 0.3}])
    with pytest.raises(PriceSourceError) as err:
        detect(state)
    assert err.value.code != INVALID_PRICE_DATA


# --- resolve / config round-trip -----------------------------------------------------


def test_detected_config_round_trips() -> None:
    state = _state(today=_hourly(DAY, key="startsAt", price_key="total"))
    detection = detect(state)
    assert detection.config == {
        "adapter": "generic_list",
        "attributes": ["today"],
        "start_key": "startsAt",
        "end_key": None,
        "price_key": "total",
        "slot_minutes": None,
        "unit": None,
    }
    rebuilt = build_adapter(detection.config)
    assert read_slots(rebuilt, state) == detection.slots


def test_resolved_adapter_ignores_new_lookalike_attributes() -> None:
    state = _state(today=_hourly(DAY))
    adapter = build_adapter(detect(state).config)
    later = _state(other=_hourly(DAY, price=99.0), today=_hourly(DAY))
    assert max(s.price for s in read_slots(adapter, later)) < 1


def test_dynamic_energy_prices_config_round_trips() -> None:
    state = load_state("dynamic_energy_prices_essent.json")
    detection = detect(state)
    assert detection.config == {"adapter": "dynamic_energy_prices"}
    assert read_slots(build_adapter(detection.config), state) == detection.slots


def test_read_slots_on_unavailable_is_transient() -> None:
    adapter = build_adapter({"adapter": "dynamic_energy_prices"})
    with pytest.raises(PriceSourceError) as err:
        read_slots(adapter, RawState("sensor.p", "unavailable", {}))
    assert err.value.code == SENSOR_UNAVAILABLE


def test_unknown_adapter_config() -> None:
    with pytest.raises(ValueError):
        build_adapter({"adapter": "nope"})


# --- PriceSlot invariants ---------------------------------------------------------------


def test_price_slot_normalises_to_utc() -> None:
    slot = PriceSlot(DAY, DAY + timedelta(hours=1), 0.3)
    assert slot.start.tzinfo is UTC
    assert slot.start == DAY


def test_price_slot_rejects_naive() -> None:
    with pytest.raises(ValueError):
        PriceSlot(datetime(2026, 12, 3), datetime(2026, 12, 3, 1), 0.3)


def test_resample_with_zone_aware_input_across_dst() -> None:
    """01:00-04:00 local on the fall-back day is 4 real hours = 16 cells."""
    start = datetime(2026, 10, 25, 1, 0, tzinfo=AMS)
    end = datetime(2026, 10, 25, 4, 0, tzinfo=AMS)
    cells = resample([PriceSlot(start, end, 0.3)])
    assert len(cells) == 16
    assert all(cell.start.tzinfo is UTC for cell in cells)


def test_no_price_list_code_still_used() -> None:
    with pytest.raises(PriceSourceError) as err:
        detect(RawState("sensor.x", "on", {}))
    assert err.value.code == NO_PRICE_LIST

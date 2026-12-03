"""Price adapters against captured and synthetic sensor states."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.thermoshift.price_source import (
    CURRENT_PRICE_ONLY,
    INVALID_PRICE_DATA,
    NO_PRICE_LIST,
    UNSUPPORTED_UNIT,
    DynamicEnergyPricesAdapter,
    GenericListAdapter,
    PriceSourceError,
    SENSOR_UNAVAILABLE,
    RawState,
    detect,
)

from .price_helpers import AMS, load_state

ESSENT = "dynamic_energy_prices_essent.json"


# --- dynamic_energy_prices (real Essent capture) ---------------------------


def test_essent_real_state_is_detected() -> None:
    detection = detect(load_state(ESSENT))
    assert detection.adapter.name == "dynamic_energy_prices"
    # 72 hourly slots (yesterday + today + tomorrow) -> 288 quarter-hours
    assert detection.slot_count == 72 * 4
    assert detection.first_start == datetime(2026, 12, 1, 23, 0, tzinfo=UTC)
    assert detection.last_end == datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    assert all(slot.minutes == 15 for slot in detection.slots)


def test_essent_values_and_utc_normalisation() -> None:
    slots = DynamicEnergyPricesAdapter().read(load_state(ESSENT))
    first = slots[0]
    assert first.start.tzinfo is UTC
    assert first.start.astimezone(AMS) == datetime(2026, 12, 2, 0, 0, tzinfo=AMS)
    assert first.price == pytest.approx(0.34794)
    assert [s.start for s in slots] == sorted(s.start for s in slots)


def test_essent_gas_sensor_is_rejected_by_unit() -> None:
    """Same format, but EUR/m³: picking the gas sensor must fail loudly."""
    with pytest.raises(PriceSourceError) as err:
        detect(load_state("dynamic_energy_prices_essent_gas.json"))
    assert err.value.code == UNSUPPORTED_UNIT


def test_current_price_only_sensor_is_explained() -> None:
    with pytest.raises(PriceSourceError) as err:
        detect(load_state("current_price_only.json"))
    assert err.value.code == CURRENT_PRICE_ONLY


@pytest.mark.parametrize("value", ["unavailable", "unknown"])
def test_unavailable_sensor_is_transient(value: str) -> None:
    with pytest.raises(PriceSourceError) as err:
        detect(RawState("sensor.x", value, {}))
    assert err.value.code == SENSOR_UNAVAILABLE
    with pytest.raises(PriceSourceError) as err:
        detect(None)
    assert err.value.code == SENSOR_UNAVAILABLE


def test_dynamic_energy_prices_bad_entry() -> None:
    state = RawState(
        "sensor.x",
        "0.3",
        {
            "unit_of_measurement": "EUR/kWh",
            "hourly_prices": [
                {"start_iso": "2026-12-03T00:00:00+01:00", "end_iso": "2026-12-03T01:00:00+01:00", "price": "n/a"}
            ],
        },
    )
    with pytest.raises(PriceSourceError) as err:
        detect(state)
    assert err.value.code == INVALID_PRICE_DATA


# --- generic_list -------------------------------------------------------------


def test_tibber_style_without_end_times() -> None:
    detection = detect(load_state("synthetic_tibber_template.json"))
    assert detection.adapter.name == "generic_list"
    assert detection.slot_count == 24 * 4  # end inferred as start + 60 min
    assert detection.min_price == pytest.approx(0.25)
    assert detection.max_price == pytest.approx(0.48)


def test_15_minute_slots_in_eur_per_mwh() -> None:
    detection = detect(load_state("synthetic_15min_eur_mwh.json"))
    assert detection.slot_count == 96
    assert detection.slots[0].price == pytest.approx(0.080)
    assert detection.max_price == pytest.approx(0.0975)


def test_explicit_keys_and_unit_override() -> None:
    state = RawState(
        "sensor.rest",
        "21.3",
        {
            "data": [
                {"t": "2026-12-03T00:00:00+01:00", "p": 21.3},
                {"t": "2026-12-03T01:00:00+01:00", "p": 25.0},
            ]
        },
    )
    adapter = GenericListAdapter(attributes=("data",), start_key="t", price_key="p", unit="ct/kWh")
    slots = adapter.read(state)
    assert [s.price for s in slots] == pytest.approx([0.213, 0.25])
    assert slots[0].end - slots[0].start == timedelta(hours=1)


def test_single_item_without_end_uses_configured_slot_length() -> None:
    state = RawState(
        "sensor.x",
        "0.3",
        {"unit_of_measurement": "EUR/kWh", "prices": [{"start": "2026-12-03T10:00:00+01:00", "price": 0.3}]},
    )
    slots = GenericListAdapter(slot_minutes=15).read(state)
    assert slots[0].minutes == 15
    assert GenericListAdapter().read(state)[0].minutes == 60


def test_naive_datetimes_need_a_time_zone() -> None:
    state = RawState(
        "sensor.x",
        "0.3",
        {"unit_of_measurement": "EUR/kWh", "prices": [{"start": "2026-12-03T10:00:00", "price": 0.3}]},
    )
    with pytest.raises(PriceSourceError) as err:
        GenericListAdapter().read(state)
    assert err.value.code == INVALID_PRICE_DATA

    slots = GenericListAdapter(naive_tz=AMS).read(state)
    assert slots[0].start == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


def test_datetime_objects_are_accepted() -> None:
    """In HA memory, some integrations keep real datetimes in attributes."""
    start = datetime(2026, 12, 3, 10, 0, tzinfo=AMS)
    state = RawState(
        "sensor.x",
        "0.3",
        {"unit_of_measurement": "EUR/kWh", "raw_today": [{"start": start, "end": start + timedelta(hours=1), "value": 0.3}]},
    )
    assert detect(state).slot_count == 4


def test_list_without_prices_is_not_matched() -> None:
    state = RawState("sensor.x", "on", {"events": [{"start": "2026-12-03T10:00:00+01:00", "title": "x"}]})
    assert not GenericListAdapter().matches(state)
    with pytest.raises(PriceSourceError) as err:
        detect(state)
    assert err.value.code == NO_PRICE_LIST

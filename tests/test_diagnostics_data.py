"""Diagnostics redaction and summaries (pure)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.thermoshift.diagnostics_data import (
    REDACTED,
    price_reading,
    price_state_summary,
    schedule_summary,
)
from custom_components.thermoshift.price_source import (
    PriceSourceError,
    RawState,
    build_adapter,
    read_slots,
)

T0 = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)


def items(count: int = 24, **extra):
    return [
        {
            "start": (T0 + timedelta(hours=i)).isoformat(),
            "price": 0.2 + i / 100,
            **extra,
        }
        for i in range(count)
    ]


def state(attributes: dict, value: str = "0.25") -> RawState:
    return RawState("sensor.x", value, attributes)


def test_summary_keeps_the_price_shape() -> None:
    summary = price_state_summary(state({"unit_of_measurement": "EUR/kWh", "prices": items()}))
    assert summary["state"] == "0.25"
    assert summary["attributes"]["unit_of_measurement"] == "EUR/kWh"
    prices = summary["attributes"]["prices"]
    assert prices["length"] == 24 and prices["sample"] == items(3)


def test_summary_copies_by_allow_list_only() -> None:
    private = {
        "api_token": "s3cret",
        "latitude": 52.123456,
        "friendly_name": "Jane's prices, Main Street 1",
        "account": {"number": 12345},
        "Main Street 1": "x",
        "customers": [{"klantnummer": 99887, "label": "Jane", "born": "1980-02-01"}],
        "position": [52.654321, 4.987654],
        "prices": items(
            tariff="Jane Doe", meterId="871689", ean=871687120000, userId=77, note={"a": 1},
            plz="10115", telefoon="0612345678", huisnummer=412, Latitude=52.987654,
            **{"Dorpsstraat 9": 1},
        ),
    }
    text = json.dumps(price_state_summary(state(private, value="Jane Doe")))
    for secret in ("s3cret", "52.1", "Jane", "Main Street", "12345", "99887", "871689", "871687120000",
                   "10115", "0612345678", "412", "52.98", "52.65", "4.98", "1980", "Dorpsstraat", "77"):
        assert secret not in text, secret
    assert '"<int>"' in text and "klantnummer" in text  # the shape stays visible


@pytest.mark.parametrize(
    "key", ["value", "total", "price", "electricity_price", "electricityPrice", "capacity_price"]
)
def test_price_values_stay_visible(key: str) -> None:
    summary = price_state_summary(state({"electricity_prices": [{key: 1.5}]}))
    assert summary["attributes"]["electricity_prices"]["sample"] == [{key: 1.5}]


def test_mapped_keys_and_number_lists_stay_visible() -> None:
    adapter = build_adapter(
        {"adapter": "generic_list", "attributes": ["data rows"], "start_key": "t", "price_key": "c"}, UTC
    )
    sensor = state({"data rows": [{"t": T0.isoformat(), "c": 31, "other": 5}], "today": [0.1, 0.2]})
    summary = price_state_summary(sensor, adapter)
    assert summary["attributes"]["data rows"]["sample"] == [{"t": T0.isoformat(), "c": 31, "other": "<int>"}]
    assert summary["attributes"]["today"]["sample"] == [0.1, 0.2]


@pytest.mark.parametrize(
    ("config", "attributes"),
    [
        ({"adapter": "dynamic_energy_prices"}, {"unit_of_measurement": "EUR/kWh"}),
        ({"adapter": "dynamic_energy_prices"}, {"unit_of_measurement": "EUR/kWh", "hourly_prices": None}),
        ({"adapter": "generic_list"}, {"unit_of_measurement": 5, "prices": items()}),
        ({"adapter": "generic_list"},
         {"unit_of_measurement": "EUR/kWh", "prices": [{"start": "9999-12-31T23:59:00-12:00", "price": 1}]}),
        ({"adapter": "generic_list"},
         {"unit_of_measurement": "EUR/kWh", "prices": [{"start": T0.isoformat(), "price": 10**400}]}),
    ],
)
def test_odd_sensors_give_a_price_error_not_a_crash(config: dict, attributes: dict) -> None:
    """Review finding: these raised KeyError / TypeError / OverflowError."""
    adapter = build_adapter(config, UTC)
    with pytest.raises(PriceSourceError):
        read_slots(adapter, state(attributes))
    assert "error" in price_reading(adapter, state(attributes), T0)
    price_state_summary(state(attributes), adapter)


def test_summary_is_json_safe() -> None:
    summary = price_state_summary(state({"today": [float("nan"), 1.0], "when": [T0]}, value="unavailable"))
    json.dumps(summary, allow_nan=False)
    assert summary["state"] == "unavailable"
    assert summary["attributes"]["when"]["sample"] == [T0.isoformat()]
    assert price_state_summary(None) is None


def test_reading() -> None:
    adapter = build_adapter({"adapter": "generic_list"}, UTC)
    reading = price_reading(adapter, state({"unit_of_measurement": "EUR/kWh", "prices": items()}), T0)
    assert reading["slots"] == 96 and reading["future_slots"] == 96
    assert reading["min_eur_kwh"] == pytest.approx(0.2) and reading["max_eur_kwh"] == pytest.approx(0.43)
    bad = state({"unit_of_measurement": "EUR/kWh", "prices": [{"start": "Jane", "price": 1}]})
    assert price_reading(adapter, bad, T0).keys() == {"error"}
    assert price_reading(None, None, T0) == {"error": "not_configured"}
    assert price_reading(adapter, None, T0) == {"error": "sensor_unavailable"}


def test_schedule_keeps_only_times() -> None:
    weekly = {"monday": [{"from": "07:00:00", "to": "22:00:00", "data": {"who": "Jane"}}], "tuesday": []}
    assert schedule_summary(weekly) == {"monday": [["07:00:00", "22:00:00"]], "tuesday": []}
    assert schedule_summary(None) is None

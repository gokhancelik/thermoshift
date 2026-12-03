"""Pure helpers behind the config / options flows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.thermoshift.flow_helpers import (
    MAPPABLE_ERRORS,
    can_map,
    guess_mapping,
    detect_price_sensor,
    list_attributes,
    manual_adapter,
    planner_defaults,
    price_preview,
    validate_planner,
    zone_error,
    zone_from_input,
    zone_label,
    zone_warning,
)
from custom_components.thermoshift.price_source import RawState, build_adapter, read_slots
from custom_components.thermoshift.settings import parse_entry

AMS = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 12, 3, 16, 10, tzinfo=UTC)


def hourly(start: datetime, hours: int, key_start="start_iso", key_end="end_iso", key_price="price"):
    items = []
    for i in range(hours):
        s = start + timedelta(hours=i)
        item = {key_start: s.isoformat(), key_price: round(0.2 + 0.01 * i, 4)}
        if key_end:
            item[key_end] = (s + timedelta(hours=1)).isoformat()
        items.append(item)
    return items


def state(attributes: dict, value: str = "0.25") -> RawState:
    return RawState("sensor.x", value, attributes)


TODAY = datetime(2026, 12, 3, tzinfo=AMS)


# --- price detection -----------------------------------------------------------------


def test_detects_and_previews_dynamic_energy_prices() -> None:
    s = state({"unit_of_measurement": "EUR/kWh", "hourly_prices": hourly(TODAY, 48)})
    detection, error = detect_price_sensor(s, NOW, AMS)
    assert error is None and detection is not None
    assert detection.adapter.name == "dynamic_energy_prices"
    preview = price_preview(detection, NOW, AMS)
    assert preview["first"] == "Thu 03 Dec 00:00"
    assert preview["last"] == "Sat 05 Dec 00:00"
    assert preview["hours_ahead"] == "31"  # 17:00 local today (current slot) to midnight tomorrow
    assert preview["min_price"] == "20.0" and preview["max_price"] == "67.0"


def test_detects_generic_list_with_naive_times_in_local_tz() -> None:
    items = [
        {"time": (TODAY + timedelta(hours=i)).replace(tzinfo=None).isoformat(), "value": 0.3}
        for i in range(48)
    ]
    detection, error = detect_price_sensor(state({"unit_of_measurement": "EUR/kWh", "prices": items}), NOW, AMS)
    assert error is None and detection is not None
    assert detection.adapter.name == "generic_list"
    assert detection.first_start == TODAY.astimezone(UTC)


@pytest.mark.parametrize(
    ("st", "code"),
    [
        (None, "sensor_unavailable"),
        (RawState("sensor.x", "unavailable", {}), "sensor_unavailable"),
        (RawState("sensor.x", "0.31", {"unit_of_measurement": "EUR/kWh"}), "current_price_only"),
        (RawState("sensor.x", "x", {"foo": "bar"}), "no_price_list"),
        (RawState("sensor.x", "x", {"unit_of_measurement": "USD/kWh", "hourly_prices": hourly(TODAY, 48)}), "unsupported_unit"),
    ],
)
def test_detection_errors(st, code: str) -> None:
    assert detect_price_sensor(st, NOW, AMS) == (None, code)


def test_only_past_prices_are_stale() -> None:
    s = state({"unit_of_measurement": "EUR/kWh", "hourly_prices": hourly(TODAY - timedelta(days=2), 24)})
    assert detect_price_sensor(s, NOW, AMS) == (None, "stale_prices")


def test_manual_mapping_reads_unknown_keys_and_round_trips() -> None:
    items = hourly(TODAY, 48, key_start="ts", key_end=None, key_price="eur")
    s = state({"data": items, "other": [1, 2], "note": "x"})
    assert list_attributes(s.attributes) == ["data"]
    assert detect_price_sensor(s, NOW, AMS)[1] in MAPPABLE_ERRORS
    adapter = manual_adapter({"attribute": "data", "start_key": " ts ", "price_key": "eur", "unit": "eur_kwh"})
    detection, error = detect_price_sensor(s, NOW, AMS, adapter)
    assert error is None and detection is not None
    # What the flow stores is exactly what the runtime reads.
    rebuilt = build_adapter(detection.config, AMS)
    assert read_slots(rebuilt, s) == detection.slots


def test_manual_mapping_with_wrong_keys_fails_cleanly() -> None:
    s = state({"data": hourly(TODAY, 48, key_start="ts", key_price="eur")})
    adapter = manual_adapter({"attribute": "data", "start_key": "nope", "price_key": "eur", "unit": "eur_kwh"})
    assert detect_price_sensor(s, NOW, AMS, adapter) == (None, "invalid_price_data")


def test_list_without_unit_is_mappable_and_prefilled() -> None:
    """Review finding: a list without a unit could never be configured."""
    attrs = {"prices": hourly(TODAY, 48, key_start="start", key_end=None)}
    assert detect_price_sensor(state(attrs), NOW, AMS) == (None, "unsupported_unit")
    assert can_map("unsupported_unit", attrs)
    assert not can_map("unsupported_unit", {**attrs, "unit_of_measurement": "USD/kWh"})
    assert not can_map("no_price_list", {"foo": "bar"})
    guess = guess_mapping(attrs)
    assert guess == {"attribute": "prices", "start_key": "start", "price_key": "price"}
    detection, error = detect_price_sensor(state(attrs), NOW, AMS, manual_adapter({**guess, "unit": "ct_kwh"}))
    assert error is None and detection is not None
    assert abs(detection.min_price - 0.002) < 1e-9  # ct/kWh converted


# --- planner options ------------------------------------------------------------------------


def test_planner_defaults_and_valid_input_round_trip() -> None:
    defaults = planner_defaults({})
    assert defaults["setback_delta"] == 2.0 and defaults["recovery_interval_minutes"] == 30
    form = {**defaults, "recovery_interval_minutes": "60", "preheat_minutes": 60.0, "peak_hours_per_day": 3.0}
    values, error = validate_planner(form)
    assert error is None
    assert values["recovery_interval_minutes"] == 60 and values["preheat_minutes"] == 60
    cfg = parse_entry(values)
    assert cfg.planner.recovery_interval == timedelta(minutes=60) and cfg.planner.peak_hours_per_day == 3.0


def test_planner_inconsistent_input_is_reported() -> None:
    form = {**planner_defaults({}), "recovery_interval_minutes": "60", "peak_hours_per_day": 1.5}
    _, error = validate_planner(form)
    assert error and "multiple" in error


# --- zones ------------------------------------------------------------------------------------


def test_zone_from_input_and_errors() -> None:
    zone = zone_from_input({"climate_entity": "climate.a", "min_temp": 16, "window_entity": ""})
    assert zone == {
        "climate_entity": "climate.a", "emitter_type": "radiators", "min_temp": 16.0,
        "max_preheat_delta": 1.5, "excluded": False,
    }
    climate = RawState("sensor.x", "heat", {"temperature": 21})
    assert zone_error(zone, climate, [], []) is None
    assert zone_error(zone, climate, [zone], []) == "zone_duplicate"
    assert zone_error(zone, climate, [], ["climate.a"]) == "zone_in_use"
    assert zone_error(zone, None, [], []) == "entity_not_found"
    assert zone_warning(RawState("climate.a", "heat_cool", {"target_temp_low": 18})) == "no_target_temperature"
    assert zone_warning(RawState("climate.a", "unavailable", {})) == "climate_unavailable"
    assert zone_warning(RawState("climate.a", "off", {"temperature": 4.5})) == "climate_off"
    assert zone_warning(climate) is None
    assert zone_label(zone, "Study") == "Study (radiators)"
    # Parsed by the runtime settings.
    (parsed,) = parse_entry({"zones": [zone]}).zones
    assert parsed.settings.min_temp == 16.0 and parsed.window_entity is None


@pytest.mark.parametrize(
    ("attributes", "error"),
    [
        ({"temperature": -4, "min_temp": -10, "max_temp": 10, "target_temp_step": 1}, "not_room_thermostat"),  # curve shift
        ({"temperature": 35, "min_temp": 20, "max_temp": 60}, "not_room_thermostat"),  # flow temperature
        ({"temperature": 21, "min_temp": 5, "max_temp": 65}, "not_room_thermostat"),  # flow range
        ({"temperature": 21, "min_temp": 5, "max_temp": 35}, None),  # generic room thermostat
        ({"temperature": 5, "min_temp": 5, "max_temp": 25}, None),  # TRV in frost protection
    ],
)
def test_heat_pump_control_entities_need_confirmation(attributes: dict, error: str | None) -> None:
    """Review finding: only room setpoints may be written (the user confirms odd ones)."""
    assert zone_warning(RawState("climate.a", "heat", attributes)) == error

"""Pure helpers used by the runtime: entry parsing, persistence, comfort windows."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.thermoshift.comfort import comfort_windows
from custom_components.thermoshift.persistence import deserialize_days, serialize_days
from custom_components.thermoshift.planner import DayDecision, Window
from custom_components.thermoshift.settings import parse_entry

AMS = ZoneInfo("Europe/Amsterdam")


def _local(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=AMS).astimezone(UTC)


# --- settings ------------------------------------------------------------------------


def test_parse_entry_defaults() -> None:
    cfg = parse_entry({"price_entity": "sensor.p", "zones": [{"climate_entity": "climate.a"}]})
    assert cfg.price_entity == "sensor.p"
    assert cfg.planner.setback_delta == 2.0
    (zone,) = cfg.zones
    assert zone.climate_entity == "climate.a" and zone.emitter_type == "radiators"
    assert zone.settings.min_temp == 17.0
    assert zone.settings.min_change_interval == timedelta(minutes=30)


def test_options_override_data() -> None:
    cfg = parse_entry(
        {"setback_delta": 2.0, "zones": [{"climate_entity": "climate.a", "min_temp": 18}]},
        {"setback_delta": 1.0, "recovery_interval_minutes": 60, "recovery_step": 0.25,
         "zones": [{"climate_entity": "climate.b", "excluded": True, "window_entity": "binary_sensor.w"}]},
    )
    assert cfg.planner.setback_delta == 1.0
    assert cfg.planner.recovery_interval == timedelta(minutes=60)
    (zone,) = cfg.zones
    assert zone.climate_entity == "climate.b" and zone.settings.excluded
    assert zone.window_entity == "binary_sensor.w"
    assert zone.settings.min_change_interval == timedelta(minutes=60)
    assert zone.settings.ramp_step == 0.25


def test_planner_key_changes_with_options() -> None:
    a = parse_entry({"setback_delta": 2.0})
    b = parse_entry({"setback_delta": 1.5})
    assert a.planner_key == parse_entry({}).planner_key
    assert a.planner_key != b.planner_key


def test_invalid_planner_option_raises() -> None:
    with pytest.raises(ValueError):
        parse_entry({"setback_delta": 9})


def test_placeholder_entry_parses() -> None:
    cfg = parse_entry({"heat_source": "heat_pump"})
    assert cfg.zones == () and cfg.price_entity is None


# --- persistence ------------------------------------------------------------------------


def test_days_round_trip() -> None:
    days = {
        date(2026, 12, 3): DayDecision(
            peaks=(Window(_local(2026, 12, 3, 17), _local(2026, 12, 3, 19)),),
            preheats=(Window(_local(2026, 12, 3, 16), _local(2026, 12, 3, 17)),),
            complete=True,
        ),
        date(2026, 12, 4): DayDecision(),
    }
    assert deserialize_days(serialize_days(days)) == days


def test_malformed_stored_days_are_dropped() -> None:
    raw = {
        "2026-12-03": {"peaks": [["nonsense", "x"]]},
        "not-a-date": {},
        "2026-12-04": {"peaks": [], "complete": True},
    }
    assert deserialize_days(raw) == {date(2026, 12, 4): DayDecision(complete=True)}
    assert deserialize_days(None) == {}


# --- comfort windows ------------------------------------------------------------------------

WEEKLY = {
    "monday": [{"from": "06:30:00", "to": "08:30:00"}, {"from": "17:00:00", "to": "22:00:00"}],
    "tuesday": [],
    "wednesday": [{"from": "07:00:00", "to": "24:00:00"}],
    "thursday": [{"from": "07:00:00", "to": "00:00:00"}],
    "friday": [{"from": "07:00:00", "to": "22:00:00"}],
}


def test_comfort_windows_for_whole_days() -> None:
    # 2026-12-02 is a Wednesday.
    windows = comfort_windows(WEEKLY, AMS, date(2026, 12, 2), 3)
    assert windows == [
        Window(_local(2026, 12, 2, 7), _local(2026, 12, 3, 0)),  # 24:00
        Window(_local(2026, 12, 3, 7), _local(2026, 12, 4, 0)),  # 00:00 as end
        Window(_local(2026, 12, 4, 7), _local(2026, 12, 4, 22)),
    ]


def test_comfort_windows_multiple_blocks_and_empty_days() -> None:
    windows = comfort_windows(WEEKLY, AMS, date(2026, 11, 30), 2)  # Monday, Tuesday
    assert windows == [
        Window(_local(2026, 11, 30, 6, 30), _local(2026, 11, 30, 8, 30)),
        Window(_local(2026, 11, 30, 17), _local(2026, 11, 30, 22)),
    ]


def test_comfort_windows_on_dst_day() -> None:
    weekly = {"sunday": [{"from": "00:00:00", "to": "24:00:00"}]}
    (window,) = comfort_windows(weekly, AMS, date(2026, 3, 29), 1)
    assert window.end - window.start == timedelta(hours=23)


def test_comfort_windows_from_time_objects_as_the_service_returns() -> None:
    """Review finding: HA returns time objects, with 24:00 as time.max."""
    weekly = {
        "wednesday": [{"from": time(7, 0), "to": time.max}],
        "thursday": [{"from": time(6, 30), "to": time(22, 0)}],
    }
    assert comfort_windows(weekly, AMS, date(2026, 12, 2), 2) == [
        Window(_local(2026, 12, 2, 7), _local(2026, 12, 3, 0)),
        Window(_local(2026, 12, 3, 6, 30), _local(2026, 12, 3, 22)),
    ]


def test_comfort_windows_skip_malformed_blocks() -> None:
    weekly = {"wednesday": [{"from": "nonsense", "to": "22:00"}, {"to": "22:00"}, {"from": "08:00:00", "to": "09:00:00"}]}
    assert comfort_windows(weekly, AMS, date(2026, 12, 2), 1) == [
        Window(_local(2026, 12, 2, 8), _local(2026, 12, 2, 9)),
    ]

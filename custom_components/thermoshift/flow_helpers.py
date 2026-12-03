"""Pure helpers for the config and options flows (no HA imports).

The flows themselves (``config_flow.py``) only build forms and call these.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, tzinfo
from typing import Any

from .planner import PeakSetbackOptions
from .price_source import (
    CURRENT_PRICE_ONLY,
    INVALID_PRICE_DATA,
    NO_PRICE_LIST,
    SENSOR_UNAVAILABLE,
    UNSUPPORTED_UNIT,
    Detection,
    DynamicEnergyPricesAdapter,
    GenericListAdapter,
    PriceSourceError,
    StateLike,
    detect,
)
from .price_source.adapters.generic_list import find_layouts
from .settings import (
    CONF_CLIMATE_ENTITY,
    CONF_EMITTER_TYPE,
    CONF_EXCLUDED,
    CONF_MAX_PREHEAT_DELTA,
    CONF_MIN_TEMP,
    CONF_RECOVERY_INTERVAL,
    CONF_WINDOW_ENTITY,
    EMITTER_RADIATORS,
    PLANNER_KEYS,
)

# Errors for which manual mapping may help (when the sensor has list
# attributes): a numeric state with an unrecognised list is "current price
# only"; a list without a unit is "unsupported unit" (the mapping asks for one).
MAPPABLE_ERRORS = frozenset({NO_PRICE_LIST, INVALID_PRICE_DATA, CURRENT_PRICE_ONLY, UNSUPPORTED_UNIT})

# A room thermostat's target is a room temperature. Heat-pump control
# entities (heating-curve shift around 0, flow temperature 25-60 °C) are not.
ROOM_TARGET_RANGE = (5.0, 30.0)
ROOM_MAX_TEMP = 40.0
PRICE_ERRORS = frozenset(
    {CURRENT_PRICE_ONLY, INVALID_PRICE_DATA, NO_PRICE_LIST, SENSOR_UNAVAILABLE, UNSUPPORTED_UNIT}
)
STALE_PRICES = "stale_prices"
UNIT_AUTO = "auto"
# Form option (translation-key safe) -> unit understood by the price adapters.
UNIT_OPTIONS = {"eur_kwh": "EUR/kWh", "eur_mwh": "EUR/MWh", "ct_kwh": "ct/kWh"}

DEFAULT_MIN_TEMP = 17.0
DEFAULT_MAX_PREHEAT_DELTA = 1.5


def detect_price_sensor(
    state: StateLike | None,
    now: datetime,
    tz: tzinfo,
    adapter: GenericListAdapter | None = None,
) -> tuple[Detection | None, str | None]:
    """Detect (or, with ``adapter``, read with a manual mapping) a price sensor.

    ``tz`` is used for date/times without an offset (as at runtime).
    Returns ``(detection, None)`` or ``(None, error_key)``.
    """
    adapters = (
        (DynamicEnergyPricesAdapter(), GenericListAdapter(naive_tz=tz))
        if adapter is None
        else (adapter,)
    )
    try:
        detection = detect(state, adapters)
    except PriceSourceError as err:
        return None, err.code if err.code in PRICE_ERRORS else INVALID_PRICE_DATA
    if detection.future_slot_count(now) == 0:
        return None, STALE_PRICES
    return detection, None


def price_preview(detection: Detection, now: datetime, tz: tzinfo) -> dict[str, str]:
    """Description placeholders for the preview step."""
    future = detection.future_slot_count(now)

    def fmt(moment: datetime) -> str:
        return moment.astimezone(tz).strftime("%a %d %b %H:%M")

    return {
        "adapter": detection.adapter.name,
        "first": fmt(detection.first_start),
        "last": fmt(detection.last_end),
        "hours_ahead": f"{future / 4:g}",
        "min_price": f"{detection.min_price * 100:.1f}",
        "max_price": f"{detection.max_price * 100:.1f}",
    }


def can_map(error: str | None, attributes: Mapping[str, Any]) -> bool:
    """Whether to offer the manual mapping step for this detection error."""
    if error not in MAPPABLE_ERRORS or not list_attributes(attributes):
        return False
    if error == UNSUPPORTED_UNIT:
        return not attributes.get("unit_of_measurement")  # a wrong unit can't be mapped away
    return True


def guess_mapping(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Pre-fill for the mapping form from whatever layout can be guessed."""
    layouts = find_layouts(attributes)
    if not layouts:
        candidates = list_attributes(attributes)
        return {"attribute": candidates[0]} if candidates else {}
    layout = layouts[0]
    guess = {"attribute": layout.attribute, "start_key": layout.start_key, "price_key": layout.price_key}
    if layout.end_key:
        guess["end_key"] = layout.end_key
    return guess


def list_attributes(attributes: Mapping[str, Any]) -> list[str]:
    """Attributes holding a non-empty list of objects (candidates for mapping)."""
    return [
        name
        for name, value in attributes.items()
        if isinstance(value, list) and any(isinstance(item, Mapping) for item in value)
    ]


def manual_adapter(user_input: Mapping[str, Any]) -> GenericListAdapter:
    """Generic-list adapter from the manual mapping form."""
    unit = UNIT_OPTIONS.get(user_input.get("unit") or UNIT_AUTO)
    return GenericListAdapter(
        attributes=(user_input["attribute"],),
        start_key=user_input["start_key"].strip(),
        end_key=(user_input.get("end_key") or "").strip() or None,
        price_key=user_input["price_key"].strip(),
        unit=unit,
    )


# --- planner options --------------------------------------------------------------------


def planner_defaults(current: Mapping[str, Any]) -> dict[str, Any]:
    """Current planner values for the form (stored values over defaults)."""
    defaults = PeakSetbackOptions()
    values = {key: current.get(key, getattr(defaults, key)) for key in PLANNER_KEYS}
    values[CONF_RECOVERY_INTERVAL] = current.get(
        CONF_RECOVERY_INTERVAL, int(defaults.recovery_interval.total_seconds() // 60)
    )
    return values


def validate_planner(user_input: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Normalise the planner form. Returns ``(values, error_message)``."""
    values: dict[str, Any] = {key: user_input[key] for key in PLANNER_KEYS if key in user_input}
    for key in ("contiguous", "only_during_comfort", "preheat_before_peak"):
        if key in values:
            values[key] = bool(values[key])
    if "preheat_minutes" in values:
        values["preheat_minutes"] = int(values["preheat_minutes"])
    interval = int(user_input.get(CONF_RECOVERY_INTERVAL, 30))
    values[CONF_RECOVERY_INTERVAL] = interval
    try:
        PeakSetbackOptions(
            **{k: v for k, v in values.items() if k != CONF_RECOVERY_INTERVAL},
            recovery_interval=timedelta(minutes=interval),
        )
    except (TypeError, ValueError) as err:
        return values, str(err)
    return values, None


# --- zones ----------------------------------------------------------------------------------


def zone_from_input(user_input: Mapping[str, Any]) -> dict[str, Any]:
    zone: dict[str, Any] = {
        CONF_CLIMATE_ENTITY: user_input[CONF_CLIMATE_ENTITY],
        CONF_EMITTER_TYPE: user_input.get(CONF_EMITTER_TYPE, EMITTER_RADIATORS),
        CONF_MIN_TEMP: float(user_input.get(CONF_MIN_TEMP, DEFAULT_MIN_TEMP)),
        CONF_MAX_PREHEAT_DELTA: float(user_input.get(CONF_MAX_PREHEAT_DELTA, DEFAULT_MAX_PREHEAT_DELTA)),
        CONF_EXCLUDED: bool(user_input.get(CONF_EXCLUDED, False)),
    }
    if user_input.get(CONF_WINDOW_ENTITY):
        zone[CONF_WINDOW_ENTITY] = user_input[CONF_WINDOW_ENTITY]
    return zone


def zone_error(
    zone: Mapping[str, Any],
    climate_state: StateLike | None,
    zones: Iterable[Mapping[str, Any]],
    used_elsewhere: Iterable[str],
) -> str | None:
    """Hard error for a zone, or None. ``zones``: this entry's other zones."""
    entity_id = zone[CONF_CLIMATE_ENTITY]
    if any(z[CONF_CLIMATE_ENTITY] == entity_id for z in zones):
        return "zone_duplicate"
    if entity_id in set(used_elsewhere):
        return "zone_in_use"  # two controllers on one thermostat would fight
    if climate_state is None:
        return "entity_not_found"
    return None


def zone_warning(climate_state: StateLike) -> str | None:
    """Reason to ask "add anyway?" for a thermostat, or None.

    Heuristics only (a floor-sensor thermostat may allow 45 °C, a flow
    control may sit at 28 °C), so the user decides. Celsius is assumed (the
    flow refuses non-metric instances).
    """
    if climate_state.state in ("unavailable", "unknown"):
        return "climate_unavailable"
    if climate_state.state == "off":
        return "climate_off"  # target often missing or a frost value while off
    attributes = climate_state.attributes
    target = _float(attributes.get("temperature"))
    if target is None:
        return "no_target_temperature"  # e.g. a range-only (low/high) entity
    low, high = ROOM_TARGET_RANGE
    max_temp = _float(attributes.get("max_temp"))
    if not low <= target <= high or (max_temp is not None and max_temp > ROOM_MAX_TEMP):
        return "not_room_thermostat"  # looks like a curve-shift / flow-temperature control
    return None


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def zone_label(zone: Mapping[str, Any], name: str | None = None) -> str:
    label = name or zone[CONF_CLIMATE_ENTITY]
    return f"{label} ({zone.get(CONF_EMITTER_TYPE, EMITTER_RADIATORS)})"

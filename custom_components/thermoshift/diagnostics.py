"""Diagnostics download (HA glue; redaction rules in ``diagnostics_data``)."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from .diagnostics_data import price_reading, price_state_summary, schedule_summary
from .views import plan_attribute, windows_attribute

# Thermostat attributes useful for debugging (nothing else is copied).
_CLIMATE_ATTRS = (
    "temperature", "current_temperature", "min_temp", "max_temp", "target_temp_step",
    "preset_mode", "preset_modes", "hvac_modes", "hvac_action", "supported_features",
)


def _climate(state: State | None) -> dict[str, Any] | None:
    if state is None:
        return None
    return {
        "state": state.state,
        **{key: state.attributes[key] for key in _CLIMATE_ATTRS if key in state.attributes},
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "home_assistant": HA_VERSION,
        "time_zone": str(dt_util.get_default_time_zone()),
        "unit": str(hass.config.units.temperature_unit),
        "entry": {"state": entry.state.value, "data": dict(entry.data), "options": dict(entry.options)},
    }
    if entry.state is not ConfigEntryState.LOADED:
        return result  # setup failed or disabled: the configuration is all there is

    runtime = entry.runtime_data
    now = dt_util.utcnow()
    saved = runtime.diagnostic_state()
    price_state = (
        hass.states.get(runtime.config.price_entity) if runtime.config.price_entity else None
    )
    zones = {}
    for zone in runtime.config.zones:
        decision = runtime.decisions.get(zone.climate_entity)
        window = hass.states.get(zone.window_entity) if zone.window_entity else None
        zones[zone.climate_entity] = {
            "thermostat": _climate(hass.states.get(zone.climate_entity)),
            "window": window.state if window else None,
            "decision": None if decision is None else {
                "status": decision.status.value,
                "write": decision.write,
                "desired": decision.desired,
                "baseline": decision.baseline,
                "offset": decision.offset,
                "rate_limited": decision.rate_limited,
            },
            "memory": saved["zones"].get(zone.climate_entity),
            "retry_at": saved["retry_at"].get(zone.climate_entity),
        }
    plan = runtime.plan
    result.update(
        now=now.isoformat(),
        enabled=saved["enabled"],
        observe_only=saved["observe_only"],
        planner=runtime.config.planner_key,
        prices={
            "error": runtime.price_error,
            "reading": price_reading(runtime.adapter, price_state, now),
            "sensor": price_state_summary(price_state, runtime.adapter),
        },
        comfort_schedule=schedule_summary(saved["schedule"]),
        plan={
            "next_24_hours": plan_attribute(plan, now),
            "peak_windows": windows_attribute(plan.peak_windows, now) if plan else [],
            "preheat_windows": windows_attribute(plan.preheat_windows, now) if plan else [],
            "days": saved["days"],
        },
        zones=zones,
        removed_zones=saved["removed"],
    )
    return result

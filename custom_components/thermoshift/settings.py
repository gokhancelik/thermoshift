"""Config entry data/options -> typed settings (pure, no HA imports).

Entry layout (options override data, so the options flow can change them):

* ``price_entity`` / ``price_adapter``: the price sensor and the adapter
  config stored by the config flow (``Detection.config``);
* ``schedule_entity`` (optional): HA ``schedule`` that defines comfort hours;
* ``weather_entity``, ``power_entity``, ``backup_heater_entity`` (optional,
  used by later planners and savings);
* ``zones``: list of ``{climate_entity, emitter_type, min_temp,
  max_preheat_delta, excluded, window_entity}``;
* planner options: see ``PLANNER_KEYS``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any

from .controller import ZoneSettings
from .planner import PeakSetbackOptions

CONF_PRICE_ENTITY = "price_entity"
CONF_PRICE_ADAPTER = "price_adapter"
CONF_SCHEDULE_ENTITY = "schedule_entity"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_POWER_ENTITY = "power_entity"
CONF_BACKUP_HEATER_ENTITY = "backup_heater_entity"
CONF_ZONES = "zones"

CONF_CLIMATE_ENTITY = "climate_entity"
CONF_EMITTER_TYPE = "emitter_type"
CONF_MIN_TEMP = "min_temp"
CONF_MAX_PREHEAT_DELTA = "max_preheat_delta"
CONF_EXCLUDED = "excluded"
CONF_WINDOW_ENTITY = "window_entity"

EMITTER_RADIATORS = "radiators"
EMITTER_UNDERFLOOR = "underfloor"

CONF_RECOVERY_INTERVAL = "recovery_interval_minutes"
# Planner option keys that map 1:1 onto PeakSetbackOptions fields.
PLANNER_KEYS = (
    "setback_delta",
    "peak_hours_per_day",
    "contiguous",
    "only_during_comfort",
    "preheat_before_peak",
    "preheat_delta",
    "preheat_minutes",
    "min_price_difference",
    "recovery_step",
)


@dataclass(frozen=True)
class ZoneConfig:
    climate_entity: str
    emitter_type: str = EMITTER_RADIATORS
    window_entity: str | None = None
    settings: ZoneSettings = field(default_factory=ZoneSettings)


@dataclass(frozen=True)
class EntryConfig:
    price_entity: str | None
    price_adapter: Mapping[str, Any] | None
    schedule_entity: str | None
    weather_entity: str | None
    zones: tuple[ZoneConfig, ...]
    planner: PeakSetbackOptions
    power_entity: str | None = None
    backup_heater_entity: str | None = None

    @property
    def planner_key(self) -> str:
        """Changes whenever a planner option changes (then old decisions are dropped)."""
        values = asdict(self.planner)
        values["recovery_interval"] = self.planner.recovery_interval.total_seconds()
        return json.dumps(values, sort_keys=True)


def parse_entry(data: Mapping[str, Any], options: Mapping[str, Any] | None = None) -> EntryConfig:
    merged = {**data, **(options or {})}
    planner_kwargs = {key: merged[key] for key in PLANNER_KEYS if key in merged}
    if CONF_RECOVERY_INTERVAL in merged:
        planner_kwargs["recovery_interval"] = timedelta(minutes=merged[CONF_RECOVERY_INTERVAL])
    planner = PeakSetbackOptions(**planner_kwargs)

    zones = []
    for raw in merged.get(CONF_ZONES, []):
        settings_kwargs: dict[str, Any] = {
            "ramp_step": planner.recovery_step,
            "min_change_interval": max(planner.recovery_interval, timedelta(minutes=30)),
        }
        if CONF_MIN_TEMP in raw:
            settings_kwargs["min_temp"] = float(raw[CONF_MIN_TEMP])
        if CONF_MAX_PREHEAT_DELTA in raw:
            settings_kwargs["max_preheat_delta"] = float(raw[CONF_MAX_PREHEAT_DELTA])
        if CONF_EXCLUDED in raw:
            settings_kwargs["excluded"] = bool(raw[CONF_EXCLUDED])
        zones.append(
            ZoneConfig(
                climate_entity=raw[CONF_CLIMATE_ENTITY],
                emitter_type=raw.get(CONF_EMITTER_TYPE, EMITTER_RADIATORS),
                window_entity=raw.get(CONF_WINDOW_ENTITY) or None,
                settings=ZoneSettings(**settings_kwargs),
            )
        )
    return EntryConfig(
        price_entity=merged.get(CONF_PRICE_ENTITY),
        price_adapter=merged.get(CONF_PRICE_ADAPTER),
        schedule_entity=merged.get(CONF_SCHEDULE_ENTITY) or None,
        weather_entity=merged.get(CONF_WEATHER_ENTITY) or None,
        zones=tuple(zones),
        planner=planner,
        power_entity=merged.get(CONF_POWER_ENTITY) or None,
        backup_heater_entity=merged.get(CONF_BACKUP_HEATER_ENTITY) or None,
    )

"""Strategy sensor (with the plan) and per-zone offset sensors (HA glue)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util

from .entity import KEY_ACTIVITY, KEY_STRATEGY, KEY_ZONE_OFFSET, ThermoshiftEntity
from .views import (
    STRATEGIES,
    next_window,
    plan_attribute,
    strategy,
    zone_attributes,
    zone_offset,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    runtime = entry.runtime_data
    entities: list[SensorEntity] = [StrategySensor(runtime, KEY_STRATEGY), ActivitySensor(runtime, KEY_ACTIVITY)]
    entities += [ZoneOffsetSensor(runtime, KEY_ZONE_OFFSET, zone) for zone in runtime.zones]
    async_add_entities(entities)


class StrategySensor(ThermoshiftEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(STRATEGIES)
    _unrecorded_attributes = frozenset({"plan"})

    @property
    def native_value(self) -> str:
        runtime = self.runtime
        step = runtime.plan.step_at(dt_util.utcnow()) if runtime.plan else None
        return strategy(step, runtime.enabled)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        runtime, now = self.runtime, dt_util.utcnow()
        peak = next_window(runtime.plan.peak_windows, now) if runtime.plan else None
        return {
            "observe_only": runtime.observe_only,
            "price_error": runtime.price_error,
            "next_peak_start": peak.start.isoformat() if peak else None,
            "next_peak_end": peak.end.isoformat() if peak else None,
            "plan": plan_attribute(runtime.plan, now),
        }


class ActivitySensor(ThermoshiftEntity, SensorEntity):
    """How many adjustments today; the record itself is in the attributes."""

    _unrecorded_attributes = frozenset({"today", "days"})

    @property
    def native_value(self) -> int:
        runtime = self.runtime
        return runtime.activity.count_today(dt_util.utcnow(), runtime.tz)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        runtime, now = self.runtime, dt_util.utcnow()
        return {
            "observe_only": runtime.observe_only,
            "today": runtime.activity.today(now, runtime.tz),
            "days": runtime.activity.days(now, runtime.tz),
        }


class ZoneOffsetSensor(ThermoshiftEntity, SensorEntity):
    """How far the zone is from its own setpoint (negative during a setback)."""

    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    @property
    def native_value(self) -> float | None:
        return zone_offset(self.runtime.decisions.get(self.zone))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        memory = self.runtime.zones[self.zone].memory
        return zone_attributes(
            self.runtime.decisions.get(self.zone),
            memory.paused_until,
            dt_util.utcnow(),
            observe_only=self.runtime.observe_only,
        )

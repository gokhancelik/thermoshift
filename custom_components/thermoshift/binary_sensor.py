"""Peak-active and per-zone override binary sensors (HA glue)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.util import dt as dt_util

from .controller import ZoneStatus
from .entity import KEY_PEAK_ACTIVE, KEY_ZONE_OVERRIDE, ThermoshiftEntity
from .views import next_window, windows_attribute

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    runtime = entry.runtime_data
    entities: list[BinarySensorEntity] = [PeakActiveSensor(runtime, KEY_PEAK_ACTIVE)]
    entities += [ZoneOverrideSensor(runtime, KEY_ZONE_OVERRIDE, zone) for zone in runtime.zones]
    async_add_entities(entities)


class PeakActiveSensor(ThermoshiftEntity, BinarySensorEntity):
    """On during a chosen peak window: reusable in other automations."""

    _unrecorded_attributes = frozenset({"peak_windows"})

    @property
    def is_on(self) -> bool:
        plan = self.runtime.plan
        return plan is not None and plan.peak_active(dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        plan, now = self.runtime.plan, dt_util.utcnow()
        windows = plan.peak_windows if plan else ()
        nxt = next_window(windows, now)
        return {
            "next_start": nxt.start.isoformat() if nxt else None,
            "next_end": nxt.end.isoformat() if nxt else None,
            "peak_windows": windows_attribute(windows, now),
        }


class ZoneOverrideSensor(ThermoshiftEntity, BinarySensorEntity):
    """On while the zone is overridden: someone changed its setpoint during a setback."""

    @property
    def is_on(self) -> bool:
        decision = self.runtime.decisions.get(self.zone)
        return decision is not None and decision.status is ZoneStatus.OVERRIDE

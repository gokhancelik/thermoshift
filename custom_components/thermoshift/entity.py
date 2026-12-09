"""Shared base for Thermoshift entities (HA glue)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, NAME
from .runtime import signal_update

if TYPE_CHECKING:
    from .runtime import ThermoshiftRuntime

# Unique-id suffixes, per entry and per zone.
KEY_ENABLED = "enabled"
KEY_OBSERVE_ONLY = "observe_only"
KEY_STRATEGY = "strategy"
KEY_ACTIVITY = "activity"
KEY_PEAK_ACTIVE = "peak_active"
KEY_ZONE_OFFSET = "offset"
KEY_ZONE_OVERRIDE = "override"
ENTRY_KEYS = (KEY_ENABLED, KEY_OBSERVE_ONLY, KEY_STRATEGY, KEY_ACTIVITY, KEY_PEAK_ACTIVE)
ZONE_KEYS = (KEY_ZONE_OFFSET, KEY_ZONE_OVERRIDE)


def unique_id(entry_id: str, key: str, zone: str | None = None) -> str:
    return f"{entry_id}_{key}" if zone is None else f"{entry_id}_{zone}_{key}"


def expected_unique_ids(entry_id: str, zones: list[str]) -> set[str]:
    ids = {unique_id(entry_id, key) for key in ENTRY_KEYS}
    ids |= {unique_id(entry_id, key, zone) for zone in zones for key in ZONE_KEYS}
    return ids


class ThermoshiftEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, runtime: ThermoshiftRuntime, key: str, zone: str | None = None) -> None:
        self.runtime = runtime
        self.zone = zone
        entry = runtime.entry
        self._attr_unique_id = unique_id(entry.entry_id, key, zone)
        self._attr_translation_key = key if zone is None else f"zone_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer=NAME,
            entry_type=DeviceEntryType.SERVICE,
        )
        if zone is not None:
            self._attr_translation_placeholders = {"zone": self._zone_name()}

    def _zone_name(self) -> str:
        """The thermostat's name, also before its integration has loaded.

        At startup the state may not exist yet, but the entity and device
        registries are already loaded: use them, then a readable entity id.
        """
        assert self.zone is not None
        hass = self.runtime.hass
        state = hass.states.get(self.zone)
        if state is not None and state.attributes.get("friendly_name"):
            return str(state.attributes["friendly_name"])
        registered = er.async_get(hass).async_get(self.zone)
        if registered is not None:
            if registered.name:
                return str(registered.name)  # set by the user: the full name
            device = dr.async_get(hass).async_get(registered.device_id) if registered.device_id else None
            device_name = (device.name_by_user or device.name) if device is not None else None
            if registered.has_entity_name and device_name:
                # As HA composes it: "<device> <entity>", or just the device.
                parts = [device_name, registered.original_name]
                return " ".join(str(part) for part in parts if part)
            if registered.original_name:
                return str(registered.original_name)
        return self.zone.split(".", 1)[-1].replace("_", " ").capitalize()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_update(self.runtime.entry.entry_id), self.async_write_ha_state
            )
        )

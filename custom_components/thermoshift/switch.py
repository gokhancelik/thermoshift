"""Master switch and observe-only switch (HA glue)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity

from .entity import KEY_ENABLED, KEY_OBSERVE_ONLY, ThermoshiftEntity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    runtime = entry.runtime_data
    async_add_entities([EnabledSwitch(runtime, KEY_ENABLED), ObserveOnlySwitch(runtime, KEY_OBSERVE_ONLY)])


class EnabledSwitch(ThermoshiftEntity, SwitchEntity):
    @property
    def is_on(self) -> bool:
        return self.runtime.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.runtime.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.runtime.async_set_enabled(False)


class ObserveOnlySwitch(ThermoshiftEntity, SwitchEntity):
    """On: plan and show what it would do, without setting any thermostat."""

    @property
    def is_on(self) -> bool:
        return self.runtime.observe_only

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.runtime.async_set_observe_only(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.runtime.async_set_observe_only(False)

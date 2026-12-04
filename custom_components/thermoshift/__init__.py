"""Thermoshift: shift heating to the cheapest hours of a dynamic tariff.

This module must not import ``homeassistant`` at import time: Python runs it
whenever any submodule (``price_source``, ``planner`` …) is imported, and those
pure-logic modules are tested without Home Assistant installed. Import HA
inside functions or under ``TYPE_CHECKING`` only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .const import DOMAIN  # pure module

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

# Plain strings (not Platform.*): this module must not import HA at import time.
PLATFORMS = ["binary_sensor", "sensor", "switch"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Thermoshift from a config entry."""
    from .runtime import ThermoshiftRuntime

    from homeassistant.helpers import entity_registry as er

    from .entity import expected_unique_ids
    from .services import async_register_services

    runtime = ThermoshiftRuntime(hass, entry)
    await runtime.async_start()  # unsubscribes itself if it fails
    entry.runtime_data = runtime

    # Drop entities of zones that were removed in the options.
    registry = er.async_get(hass)
    expected = expected_unique_ids(entry.entry_id, list(runtime.zones))
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.unique_id not in expected:
            registry.async_remove(registered.entity_id)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_register_services(hass)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    Thermostats go back to their own setpoints only when the entry is being
    disabled; a reload (options change, restart) continues from the stored
    state, and removal restores in ``async_remove_entry``.
    """
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_stop(restore=entry.disabled_by is not None)

    from homeassistant.config_entries import ConfigEntryState

    from .services import async_unregister_services

    # This entry still counts as loaded here; remove the services when no other is.
    if not any(
        other.state is ConfigEntryState.LOADED and other.entry_id != entry.entry_id
        for other in hass.config_entries.async_entries(DOMAIN)
    ):
        async_unregister_services(hass, force=True)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Entry deleted: put thermostats back on their own setpoints, drop the store."""
    from homeassistant.helpers.storage import Store

    from .runtime import STORAGE_VERSION, ThermoshiftRuntime, storage_key

    try:
        runtime = ThermoshiftRuntime(hass, entry)
    except Exception:  # broken config: at least don't leave the store behind
        await Store(hass, STORAGE_VERSION, storage_key(entry.entry_id)).async_remove()
        raise
    await runtime.async_restore_and_remove()


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)

"""Thermoshift: shift heating to the cheapest hours of a dynamic tariff.

This module must not import ``homeassistant`` at import time: Python runs it
whenever any submodule (``price_source``, ``planner`` …) is imported, and those
pure-logic modules are tested without Home Assistant installed. Import HA
inside functions or under ``TYPE_CHECKING`` only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Thermoshift from a config entry."""
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return True

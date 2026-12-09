"""Describe Thermoshift's adjustment events in the logbook (HA glue)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.core import Event, HomeAssistant, callback

from .const import DOMAIN, EVENT_ADJUSTMENT, NAME


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, Any]]], None],
) -> None:
    @callback
    def describe(event: Event) -> dict[str, Any]:
        data = event.data
        previous = data.get("previous")
        was = f", was {previous} °C" if previous is not None else ""
        verb = "would set" if data.get("observed") else "set"
        return {
            "name": NAME,
            "message": f"{verb} {data.get('value')} °C ({data.get('status')}{was})",
            "entity_id": data.get("entity_id"),
        }

    async_describe_event(DOMAIN, EVENT_ADJUSTMENT, describe)

"""Services: replan, pause_zone, resume_zone (HA glue)."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from .runtime import ThermoshiftRuntime

SERVICE_REPLAN = "replan"
SERVICE_PAUSE_ZONE = "pause_zone"
SERVICE_RESUME_ZONE = "resume_zone"
ATTR_DURATION = "duration"

PAUSE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
        vol.Required(ATTR_DURATION): vol.All(
            cv.positive_time_period, vol.Range(min=timedelta(minutes=1), max=timedelta(days=30))
        ),
    }
)
RESUME_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_ids})


def _runtimes(hass: HomeAssistant) -> list[ThermoshiftRuntime]:
    return [
        entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


def _runtime_for(hass: HomeAssistant, entity_id: str) -> ThermoshiftRuntime:
    for runtime in _runtimes(hass):
        if entity_id in runtime.zones:
            return runtime
    configured = any(
        zone.get("climate_entity") == entity_id
        for entry in hass.config_entries.async_entries(DOMAIN)
        for zone in {**entry.data, **entry.options}.get("zones") or []
        if isinstance(zone, dict)
    )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="zone_not_loaded" if configured else "not_a_zone",
        translation_placeholders={"entity_id": entity_id},
    )


def _group(hass: HomeAssistant, entity_ids: list[str]) -> list[tuple[ThermoshiftRuntime, list[str]]]:
    """Zones per runtime (validated first, so nothing changes on an error)."""
    groups: dict[int, tuple[ThermoshiftRuntime, list[str]]] = {}
    for entity_id in entity_ids:
        runtime = _runtime_for(hass, entity_id)
        groups.setdefault(id(runtime), (runtime, []))[1].append(entity_id)
    return list(groups.values())


def async_register_services(hass: HomeAssistant) -> None:
    """Register once (the first entry); they act on every loaded entry."""
    if hass.services.has_service(DOMAIN, SERVICE_REPLAN):
        return

    async def replan(call: ServiceCall) -> None:
        for runtime in _runtimes(hass):
            await runtime.async_update()

    async def pause_zone(call: ServiceCall) -> None:
        until = dt_util.utcnow() + call.data[ATTR_DURATION]
        for runtime, entity_ids in _group(hass, call.data[ATTR_ENTITY_ID]):
            await runtime.async_pause_zones(entity_ids, until)

    async def resume_zone(call: ServiceCall) -> None:
        for runtime, entity_ids in _group(hass, call.data[ATTR_ENTITY_ID]):
            await runtime.async_pause_zones(entity_ids, None)

    hass.services.async_register(DOMAIN, SERVICE_REPLAN, replan)
    hass.services.async_register(DOMAIN, SERVICE_PAUSE_ZONE, pause_zone, schema=PAUSE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_RESUME_ZONE, resume_zone, schema=RESUME_SCHEMA)


def async_unregister_services(hass: HomeAssistant, *, force: bool = False) -> None:
    """Remove the services once no entry is loaded any more."""
    if not force and _runtimes(hass):
        return
    for service in (SERVICE_REPLAN, SERVICE_PAUSE_ZONE, SERVICE_RESUME_ZONE):
        hass.services.async_remove(DOMAIN, service)

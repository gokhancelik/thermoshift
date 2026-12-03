"""Home Assistant glue: read inputs, plan, apply, persist (thin layer).

All decisions are made by the pure modules (``price_source``, ``planner``,
``controller``); this class only moves data between them and HA:

* re-plans every 15 minutes and whenever the price sensor, a zone's
  thermostat or a window sensor changes;
* applies each zone's decision with ``climate.set_temperature``;
* persists planner decisions and zone memory with ``Store`` so a restart
  continues the current setback instead of re-deciding it;
* keeps already-decided windows (setback, pre-heat, recovery) going while the
  price sensor is briefly unavailable, e.g. right after a restart;
* raises a repair issue when prices stay unavailable, while zones without a
  valid plan step fall back to their own schedule.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_ON
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .comfort import comfort_windows
from .const import DOMAIN
from .controller import ThermostatView, ZoneController, ZoneDecision, ZoneMemory
from .persistence import deserialize_days, serialize_days
from .planner import DayDecisions, PeakSetbackPlanner, Plan, PlanRequest, Window
from .price_source import PriceAdapter, PriceSlot, PriceSourceError, build_adapter, read_slots
from .settings import EntryConfig, parse_entry

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
SAVE_DELAY = 10  # seconds
ISSUE_NO_PRICES = "prices_unavailable"
ISSUE_DELAY = timedelta(minutes=15)  # tolerate short outages (restarts)
COMFORT_DAYS = 3  # yesterday, today, tomorrow (whole days, see AGENTS.md)


def signal_update(entry_id: str) -> str:
    return f"{DOMAIN}_update_{entry_id}"


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def thermostat_view(state: State | None, window: State | None) -> ThermostatView:
    if state is None:
        return ThermostatView(available=False, hvac_mode=None, target=None)
    attrs = state.attributes
    return ThermostatView(
        available=state.state not in ("unavailable", "unknown"),
        hvac_mode=state.state,
        target=_float(attrs.get(ATTR_TEMPERATURE)),
        min_temp=_float(attrs.get("min_temp")),
        max_temp=_float(attrs.get("max_temp")),
        step=_float(attrs.get("target_temp_step")) or 0.5,
        preset_mode=attrs.get("preset_mode"),
        window_open=window is not None and window.state == STATE_ON,
    )


class ThermoshiftRuntime:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.config: EntryConfig = parse_entry(entry.data, entry.options)
        self.planner = PeakSetbackPlanner(self.config.planner)
        self.adapter: PriceAdapter | None = None
        if self.config.price_adapter:
            self.adapter = build_adapter(self.config.price_adapter, self.tz)
        self.zones: dict[str, ZoneController] = {
            zone.climate_entity: ZoneController(zone.settings) for zone in self.config.zones
        }
        self.decisions: dict[str, ZoneDecision] = {}
        self.plan: Plan | None = None
        self.enabled = True
        self.price_error: str | None = None
        self._price_error_since: datetime | None = None
        self._days: DayDecisions | None = None
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._lock = asyncio.Lock()
        self._unsubs: list[Any] = []

    @property
    def tz(self) -> tzinfo:
        return dt_util.get_default_time_zone()

    @property
    def issue_id(self) -> str:
        return f"{ISSUE_NO_PRICES}_{self.entry.entry_id}"

    # --- lifecycle -------------------------------------------------------------------

    async def async_start(self) -> None:
        await self._async_load()
        tracked = [zone.climate_entity for zone in self.config.zones]
        tracked += [zone.window_entity for zone in self.config.zones if zone.window_entity]
        if self.config.price_entity:
            tracked.append(self.config.price_entity)
        if tracked:
            self._unsubs.append(
                async_track_state_change_event(self.hass, tracked, self._handle_state_event)
            )
        self._unsubs.append(
            async_track_time_change(self.hass, self._handle_tick, minute=(0, 15, 30, 45), second=5)
        )
        await self.async_update()

    async def async_stop(self, *, restore: bool) -> None:
        """Stop listening. With ``restore``, put every zone back on its baseline."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if restore:
            await self.async_update(restore=True)
        ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
        await self._store.async_save(self._data_to_save())

    async def async_set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        await self.async_update()

    @callback
    def _handle_state_event(self, event: Event) -> None:
        self.hass.async_create_task(self.async_update())

    @callback
    def _handle_tick(self, now: datetime) -> None:
        self.hass.async_create_task(self.async_update())

    # --- the cycle ------------------------------------------------------------------------

    async def async_update(self, *, restore: bool = False) -> None:
        """One control cycle. ``restore`` puts zones back on their baseline
        (used on unload) without changing the persisted enabled switch."""
        async with self._lock:
            now = dt_util.utcnow()
            prices = self._read_prices(now)
            comfort = await self._async_comfort_windows(now)
            # Without prices the planner still continues decided windows
            # (they were made from valid data) from ``previous``.
            self.plan = self.planner.plan(
                PlanRequest(prices or [], self.tz, now, comfort_windows=comfort, previous=self._days)
            )
            self._days = dict(self.plan.days)
            step = self.plan.step_at(now)
            enabled = self.enabled and not restore
            self._update_issue(now, enabled)

            for zone in self.config.zones:
                controller = self.zones[zone.climate_entity]
                window = self.hass.states.get(zone.window_entity) if zone.window_entity else None
                view = thermostat_view(self.hass.states.get(zone.climate_entity), window)
                decision = controller.evaluate(view, step, now, enabled=enabled)
                if decision.write is not None and await self._async_write(zone.climate_entity, decision.write):
                    controller.record_write(decision.write, now)
                self.decisions[zone.climate_entity] = decision

            self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        async_dispatcher_send(self.hass, signal_update(self.entry.entry_id))

    def _read_prices(self, now: datetime) -> list[PriceSlot] | None:
        if self.adapter is None or not self.config.price_entity:
            self._set_price_error("not_configured", now)
            return None
        try:
            slots = read_slots(self.adapter, self.hass.states.get(self.config.price_entity))
        except PriceSourceError as err:
            if self.price_error != err.code:
                _LOGGER.warning("Price sensor %s: %s", self.config.price_entity, err)
            self._set_price_error(err.code, now)
            return None
        if not any(slot.end > now for slot in slots):
            self._set_price_error("stale", now)  # only past prices: never plan on them
            return None
        self.price_error = None
        self._price_error_since = None
        return slots

    def _set_price_error(self, code: str, now: datetime) -> None:
        if self.price_error is None:
            self._price_error_since = now
        self.price_error = code

    async def _async_comfort_windows(self, now: datetime) -> list[Window] | None:
        entity_id = self.config.schedule_entity
        if not entity_id:
            return None
        try:
            response = await self.hass.services.async_call(
                "schedule", "get_schedule", {ATTR_ENTITY_ID: entity_id},
                blocking=True, return_response=True,
            )
            weekly = (response or {})[entity_id]
        except (HomeAssistantError, KeyError, TypeError) as err:
            # Unknown comfort hours: set nothing back (conservative).
            _LOGGER.warning("Cannot read schedule %s: %s", entity_id, err)
            return []
        first_day = now.astimezone(self.tz).date() - timedelta(days=1)
        return comfort_windows(weekly, self.tz, first_day, COMFORT_DAYS)

    async def _async_write(self, entity_id: str, temperature: float) -> bool:
        try:
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: temperature},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Setting %s to %s failed: %s", entity_id, temperature, err)
            return False
        return True

    def _update_issue(self, now: datetime, enabled: bool) -> None:
        broken = (
            self.price_error is not None
            and self._price_error_since is not None
            and now - self._price_error_since >= ISSUE_DELAY
        )
        if broken and enabled and self.config.zones:
            ir.async_create_issue(
                self.hass, DOMAIN, self.issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_PRICES,
                translation_placeholders={"entity_id": self.config.price_entity or "-"},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)

    # --- persistence ------------------------------------------------------------------------

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "planner_key": self.config.planner_key,
            "days": serialize_days(self._days or {}),
            "zones": {eid: c.memory.to_dict() for eid, c in self.zones.items()},
        }

    async def _async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.enabled = bool(data.get("enabled", True))
        if data.get("planner_key") == self.config.planner_key:
            self._days = deserialize_days(data.get("days"))  # options unchanged
        for entity_id, raw in (data.get("zones") or {}).items():
            if entity_id in self.zones:
                self.zones[entity_id].memory = ZoneMemory.from_dict(raw)

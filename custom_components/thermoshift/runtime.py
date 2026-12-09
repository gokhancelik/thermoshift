"""Home Assistant glue: read inputs, plan, apply, persist (thin layer).

All decisions are made by the pure modules (``price_source``, ``planner``,
``controller``); this class only moves data between them and HA:

* re-plans every 15 minutes and whenever the price sensor, a window sensor or
  a relevant attribute of a zone's thermostat changes;
* applies each zone's decision with ``climate.set_temperature`` (with a
  timeout; a failing zone is retried after ``RETRY_DELAY`` and never stops
  the other zones);
* persists planner decisions and zone memory with ``Store`` so a restart or
  reload continues the current setback instead of re-deciding it;
* keeps already-decided windows (setback, pre-heat, recovery) going while the
  price sensor is briefly unavailable, e.g. right after a restart;
* raises a repair issue when prices stay unavailable, while zones without a
  valid plan step fall back to their own schedule;
* restores every zone's own setpoint when the entry is disabled or removed
  (not on a reload: persisted memory continues from where it was);
* in observe-only mode writes nothing except taking its own setbacks back, and
  reports what it would have set.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_ON
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .activity import STATUS_RESTORE, ActivityLog, Adjustment, activity_status
from .comfort import comfort_windows
from .const import CONF_START_OBSERVE_ONLY, DOMAIN, EVENT_ADJUSTMENT
from .controller import ThermostatView, ZoneController, ZoneDecision, ZoneMemory, ZoneStatus
from .persistence import deserialize_days, serialize_days
from .planner import DayDecisions, PeakSetbackPlanner, Plan, PlanRequest, StepReason, Window
from .price_source import PriceAdapter, PriceSlot, PriceSourceError, build_adapter, read_slots
from .settings import CONF_CLIMATE_ENTITY, CONF_ZONES, EntryConfig, ZoneConfig, parse_entry

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
SAVE_DELAY = 10  # seconds
ISSUE_NO_PRICES = "prices_unavailable"
ISSUE_DELAY = timedelta(minutes=15)  # tolerate short outages (restarts)
COMFORT_DAYS = 3  # yesterday, today, tomorrow (whole days, see AGENTS.md)
SERVICE_TIMEOUT = 30  # seconds
RETRY_DELAY = timedelta(minutes=5)  # after a failed write
REMOVED_ZONE_EXPIRY = timedelta(hours=24)  # give up restoring a removed zone
PEAK_COUNT_MAX_GAP = timedelta(minutes=20)  # longer gaps (restart) aren't counted as peak time
# Thermostat attributes that matter to the controller (others, like the
# current temperature, change constantly and don't need a new cycle).
RELEVANT_CLIMATE_ATTRS = (ATTR_TEMPERATURE, "min_temp", "max_temp", "target_temp_step", "preset_mode")


def signal_update(entry_id: str) -> str:
    return f"{DOMAIN}_update_{entry_id}"


def storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}"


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
        step_reported=bool(_float(attrs.get("target_temp_step"))),
        preset_mode=attrs.get("preset_mode"),
        window_open=window is not None and window.state == STATE_ON,
    )


def climate_change_is_relevant(old: State | None, new: State | None) -> bool:
    if old is None or new is None or old.state != new.state:
        return True
    return any(old.attributes.get(a) != new.attributes.get(a) for a in RELEVANT_CLIMATE_ATTRS)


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
        self.observe_only = False
        self.activity = ActivityLog()
        # Observing: zone -> (plan status, plan offset, effective offset) last seen.
        self._would: dict[str, tuple[Any, float | None, float]] = {}
        self._failed_write: set[str] = set()  # zones whose last write attempt failed
        self._peak_counted: tuple[datetime, bool] | None = None  # last cycle and whether it was in a peak
        self.price_error: str | None = None
        self._price_error_since: datetime | None = None
        self._days: DayDecisions | None = None
        self._weekly: Mapping[str, Any] | None = None  # last good schedule
        self._retry_at: dict[str, datetime] = {}
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, storage_key(entry.entry_id))
        self._lock = asyncio.Lock()
        self._unsubs: list[Any] = []
        self._stopped = False
        # Zones removed from the config that may still show our setpoint:
        # restored (retried every cycle until done or expired), then forgotten.
        self._removed: dict[str, tuple[ZoneMemory, datetime]] = {}

    @property
    def tz(self) -> tzinfo:
        return dt_util.get_default_time_zone()

    @property
    def issue_id(self) -> str:
        return f"{ISSUE_NO_PRICES}_{self.entry.entry_id}"

    # --- lifecycle -------------------------------------------------------------------

    async def async_start(self) -> None:
        """Load state, subscribe and run the first cycle; cleans up if that fails."""
        try:
            await self._async_load()
            climates = [zone.climate_entity for zone in self.config.zones]
            others = [zone.window_entity for zone in self.config.zones if zone.window_entity]
            if self.config.price_entity:
                others.append(self.config.price_entity)
            if climates:
                self._unsubs.append(
                    async_track_state_change_event(self.hass, climates, self._handle_climate_event)
                )
            if others:
                self._unsubs.append(
                    async_track_state_change_event(self.hass, others, self._handle_state_event)
                )
            self._unsubs.append(
                async_track_time_change(self.hass, self._handle_tick, minute=(0, 15, 30, 45), second=5)
            )
            await self.async_update()
        except BaseException:
            self._unsubscribe()
            self._stopped = True
            raise

    async def async_stop(self, *, restore: bool) -> None:
        """Stop listening. With ``restore``, put every zone back on its baseline.

        Waits for a running cycle (bounded by the service timeouts), so the
        saved state includes its writes before a reload or removal reads it.
        """
        self._unsubscribe()
        async with self._lock:
            if restore and not self._stopped:
                await self._async_cycle(restore=True)
            self._stopped = True
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            await self._store.async_save(self._data_to_save())

    async def async_restore_and_remove(self) -> None:
        """For a removed entry: restore zones from the stored memory, delete the store."""
        try:
            async with self._lock:
                await self._async_load()
                await self._async_cycle(restore=True)
                self._stopped = True
        finally:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            await self._store.async_remove()

    async def async_pause_zones(self, entity_ids: list[str], until: datetime | None) -> None:
        """Pause zones until ``until`` (back to their own setpoint), or resume them (None)."""
        async with self._lock:
            for entity_id in entity_ids:
                self.zones[entity_id].memory.paused_until = until
        await self.async_update()

    async def async_set_enabled(self, enabled: bool) -> None:
        async with self._lock:  # never flips between two zones of a running cycle
            self.enabled = enabled
            await self._store.async_save(self._data_to_save())  # survives a crash
        await self.async_update()

    async def async_set_observe_only(self, observe_only: bool) -> None:
        async with self._lock:
            self.observe_only = observe_only
            await self._store.async_save(self._data_to_save())
        await self.async_update()

    def _unsubscribe(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _handle_climate_event(self, event: Event[EventStateChangedData]) -> None:
        if climate_change_is_relevant(event.data["old_state"], event.data["new_state"]):
            self._schedule_update()

    @callback
    def _handle_state_event(self, event: Event[EventStateChangedData]) -> None:
        self._schedule_update()

    @callback
    def _handle_tick(self, now: datetime) -> None:
        self._schedule_update()

    @callback
    def _schedule_update(self) -> None:
        if not self._stopped:
            # Tracked by the entry: unload waits for it (it returns early once stopped).
            self.entry.async_create_task(self.hass, self.async_update(), f"{DOMAIN} update")

    # --- the cycle ------------------------------------------------------------------------

    async def async_update(self) -> None:
        async with self._lock:
            if self._stopped:
                return  # queued before the stop
            await self._async_cycle(restore=False)
            self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        async_dispatcher_send(self.hass, signal_update(self.entry.entry_id))

    async def _async_cycle(self, *, restore: bool) -> None:
        """One control cycle (caller holds the lock). ``restore`` puts zones
        back on their baseline (disable / removal) without changing the
        persisted enabled switch."""
        now = dt_util.utcnow()
        enabled = self.enabled and not restore
        if self._removed:
            await self._async_release_removed_zones(now)
        if not restore:
            # Also while disabled: peak_active / plan stay usable for other
            # automations; ``enabled`` only gates what zones do.
            await self._async_replan(now)
        step = self.plan.step_at(now) if self.plan else None
        if not restore:
            self._count_peak_time(now, step)
        self._update_issue(now, enabled)

        for zone in self.config.zones:
            try:
                await self._async_update_zone(zone, step, now, enabled=enabled, restore=restore)
            except Exception:  # one broken zone must not stop the others
                _LOGGER.exception("Updating %s failed", zone.climate_entity)

    async def _async_release_removed_zones(self, now: datetime) -> None:
        """Zones removed in the options: put them back on their own setpoint.

        Kept (and persisted) while the thermostat is unavailable, off/away
        with our value, or the write fails; dropped once restored, once it no
        longer shows our value, or after ``REMOVED_ZONE_EXPIRY``.
        """
        controlled_elsewhere = self._zones_of_other_entries()
        for entity_id, (memory, since) in list(self._removed.items()):
            if now - since >= REMOVED_ZONE_EXPIRY or entity_id in controlled_elsewhere:
                del self._removed[entity_id]  # expired, or another entry controls it now
                continue
            retry_at = self._retry_at.get(entity_id)
            if retry_at is not None and now < retry_at:
                continue
            try:
                if await self._async_release_zone(entity_id, memory, now):
                    del self._removed[entity_id]
            except Exception:
                _LOGGER.exception("Restoring removed zone %s failed", entity_id)

    def _zones_of_other_entries(self) -> set[str]:
        used: set[str] = set()
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self.entry.entry_id:
                continue
            for zone in {**entry.data, **entry.options}.get(CONF_ZONES) or []:
                if isinstance(zone, dict) and zone.get(CONF_CLIMATE_ENTITY):
                    used.add(zone[CONF_CLIMATE_ENTITY])  # raw read: a broken entry can't stop us
        return used

    async def _async_release_zone(self, entity_id: str, memory: ZoneMemory, now: datetime) -> bool:
        """One restore attempt; True when there is nothing left to do.

        Works on a copy of the stored memory, so a failed attempt never
        changes what "our value" is.
        """
        view = thermostat_view(self.hass.states.get(entity_id), None)
        if not view.available or view.target is None:
            return False  # try again later
        controller = ZoneController(memory=ZoneMemory.from_dict(memory.to_dict()))
        if view.active:
            value = controller.evaluate(view, None, now, enabled=False).write
        else:
            value = controller.restore_value(view)
            if value is None:
                ours = memory.last_written is not None and any(
                    v is not None and abs(view.target - v) < 0.01
                    for v in (memory.last_written, memory.write_from)
                )
                return not ours  # off / away still showing our value: wait
        if value is None:
            return True  # back on its own setpoint already
        if await self._async_write(entity_id, value):
            self._retry_at.pop(entity_id, None)
            self._record(Adjustment(now, entity_id, STATUS_RESTORE, view.target, value))
            return True
        self._retry_at[entity_id] = now + RETRY_DELAY
        return False

    async def _async_replan(self, now: datetime) -> None:
        prices = self._read_prices(now)
        comfort, comfort_ok = await self._async_comfort_windows(now)
        if not comfort_ok:
            return  # unknown comfort hours: keep the last plan, decide nothing new
        # Without prices the planner still continues decided windows
        # (they were made from valid data) from ``previous``.
        self.plan = self.planner.plan(
            PlanRequest(prices or [], self.tz, now, comfort_windows=comfort, previous=self._days)
        )
        self._days = dict(self.plan.days)

    async def _async_update_zone(
        self, zone: ZoneConfig, step: Any, now: datetime, *, enabled: bool, restore: bool
    ) -> None:
        entity_id = zone.climate_entity
        controller = self.zones[entity_id]
        window = self.hass.states.get(zone.window_entity) if zone.window_entity else None
        view = thermostat_view(self.hass.states.get(entity_id), window)
        # Observing: control as if disabled (own setbacks are taken back, nothing
        # else is written), but report what the plan would set.
        observing = enabled and self.observe_only
        decision = controller.evaluate(view, step, now, enabled=enabled and not observing)
        if restore and decision.status is ZoneStatus.INACTIVE:
            # Window open / away: still take our setpoint back off the device.
            value = controller.restore_value(view)
            if value is not None:
                decision = ZoneDecision(ZoneStatus.DISABLED, write=value, desired=value, baseline=value)
        if observing:
            preview = controller.preview(view, step, now)
            self.decisions[entity_id] = preview
            self._record_would(now, entity_id, preview, step)
        else:
            self.decisions[entity_id] = decision
            self._would.pop(entity_id, None)
        if decision.write is None:
            return
        retry_at = self._retry_at.get(entity_id)
        if retry_at is not None and now < retry_at and not restore:
            return
        memory = controller.memory
        resend = (  # the same value, sent before and still waiting for the device: not a new change
            memory.write_from is not None
            and memory.last_written is not None
            and abs(memory.last_written - decision.write) < 0.01
            and entity_id not in self._failed_write  # the earlier attempt failed: this one is the change
        )
        if await self._async_write(entity_id, decision.write):
            self._retry_at.pop(entity_id, None)
            self._failed_write.discard(entity_id)
            controller.record_write(decision.write, now, previous=view.target)
            if not resend:
                self._record(Adjustment(
                    now, entity_id, activity_status(decision.status.value), view.target, decision.write
                ))
        else:
            # The device may still apply it (slow cloud calls): keep it pending.
            controller.record_failed_write(decision.write, now, previous=view.target)
            self._failed_write.add(entity_id)
            self._retry_at[entity_id] = now + RETRY_DELAY

    def _record(self, adjustment: Adjustment) -> None:
        self.activity.add(adjustment, self.tz)
        self.hass.bus.async_fire(
            EVENT_ADJUSTMENT,
            {
                ATTR_ENTITY_ID: adjustment.zone,
                "status": adjustment.status,
                "previous": adjustment.previous,
                "value": adjustment.value,
                "observed": adjustment.observed,
            },
        )

    def _record_would(self, now: datetime, entity_id: str, preview: ZoneDecision, step: Any) -> None:
        """Observing: record each change of the plan (not a baseline move that only
        shifts the effective offset, e.g. through the floor)."""
        if preview.desired is None or preview.baseline is None or preview.status is ZoneStatus.INACTIVE:
            self._would.pop(entity_id, None)  # nothing to compare when it comes back
            return
        key = (preview.status, step.offset if step is not None else None)
        last = self._would.get(entity_id)
        self._would[entity_id] = (*key, preview.offset)
        if last is None or last[:2] == key:
            return
        previous = preview.baseline + last[2]
        if abs(previous - preview.desired) > 0.01:
            self._record(Adjustment(
                now, entity_id, activity_status(preview.status.value), previous, preview.desired, observed=True
            ))

    def _count_peak_time(self, now: datetime, step: Any) -> None:
        """Minutes per local day in a peak: each interval between cycles counts
        if the plan was in a peak at its start (gaps like a restart don't)."""
        last = self._peak_counted
        self._peak_counted = (now, step is not None and step.reason is StepReason.PEAK)
        if last is not None and last[1] and timedelta(0) < now - last[0] <= PEAK_COUNT_MAX_GAP:
            self.activity.add_peak_span(last[0], now, self.tz)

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

    async def _async_comfort_windows(self, now: datetime) -> tuple[list[Window] | None, bool]:
        """Comfort windows and whether they are known (False: don't re-plan)."""
        entity_id = self.config.schedule_entity
        if not entity_id:
            return None, True
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT):
                response = await self.hass.services.async_call(
                    "schedule", "get_schedule", {ATTR_ENTITY_ID: entity_id},
                    blocking=True, return_response=True,
                )
            self._weekly = (response or {})[entity_id]
        except Exception as err:  # noqa: BLE001 - any failure: use the last good schedule
            if self._weekly is None:
                _LOGGER.warning("Cannot read schedule %s: %s", entity_id, err)
                return None, False
            _LOGGER.debug("Cannot read schedule %s, using the last one: %s", entity_id, err)
        first_day = now.astimezone(self.tz).date() - timedelta(days=1)
        return comfort_windows(self._weekly, self.tz, first_day, COMFORT_DAYS), True

    async def _async_write(self, entity_id: str, temperature: float) -> bool:
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT):
                await self.hass.services.async_call(
                    "climate", "set_temperature",
                    {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: temperature},
                    blocking=True,
                )
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning("Setting %s to %s failed: %s", entity_id, temperature, err)
            return False
        except Exception:
            _LOGGER.exception("Setting %s to %s failed", entity_id, temperature)
            return False
        return True

    def _update_issue(self, now: datetime, enabled: bool) -> None:
        broken = (
            self.config.price_entity is not None
            and self.price_error is not None
            and self._price_error_since is not None
            and now - self._price_error_since >= ISSUE_DELAY
        )
        if broken and enabled and self.config.zones:
            ir.async_create_issue(
                self.hass, DOMAIN, self.issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_PRICES,
                translation_placeholders={"entity_id": self.config.price_entity or ""},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)

    # --- persistence ------------------------------------------------------------------------

    def diagnostic_state(self) -> dict[str, Any]:
        """The persisted state plus what only lives in memory (for diagnostics)."""
        return {
            **self._data_to_save(),
            "schedule": self._weekly,
            "retry_at": {eid: at.isoformat() for eid, at in self._retry_at.items()},
        }

    def _data_to_save(self) -> dict[str, Any]:
        self.activity.prune(dt_util.utcnow(), self.tz)
        return {
            "enabled": self.enabled,
            "observe_only": self.observe_only,
            "activity": self.activity.to_dict(),
            "planner_key": self.config.planner_key,
            "days": serialize_days(self._days or {}),
            "zones": {eid: c.memory.to_dict() for eid, c in self.zones.items()},
            "removed": {
                eid: {"memory": memory.to_dict(), "since": since.isoformat()}
                for eid, (memory, since) in self._removed.items()
            },
        }

    async def _async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.enabled = bool(data.get("enabled", True))
        self.observe_only = bool(
            data.get("observe_only", self.entry.data.get(CONF_START_OBSERVE_ONLY, False))
        )
        self.activity = ActivityLog.from_dict(data.get("activity"))
        if data.get("planner_key") == self.config.planner_key:
            self._days = deserialize_days(data.get("days"))  # options unchanged
        for entity_id, raw in (data.get("zones") or {}).items():
            try:
                memory = ZoneMemory.from_dict(raw)
            except (AttributeError, TypeError, ValueError):
                _LOGGER.warning("Ignoring corrupt stored state for %s", entity_id)
                continue
            if entity_id in self.zones:
                self.zones[entity_id].memory = memory
            elif memory.last_written is not None:
                self._removed[entity_id] = (memory, dt_util.utcnow())
        for entity_id, raw in (data.get("removed") or {}).items():
            if entity_id in self.zones or entity_id in self._removed:
                continue  # added back as a zone
            try:
                self._removed[entity_id] = (
                    ZoneMemory.from_dict(raw["memory"]),
                    datetime.fromisoformat(raw["since"]),
                )
            except (KeyError, AttributeError, TypeError, ValueError):
                _LOGGER.warning("Ignoring corrupt stored state for removed zone %s", entity_id)

"""Entities and services (need the real HA harness)."""

from __future__ import annotations

from tests.conftest import HAS_HA_FIXTURES, requires_ha

pytestmark = requires_ha

if HAS_HA_FIXTURES:
    import json
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    import pytest
    import voluptuous as vol
    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
        async_mock_service,
    )

    from custom_components.thermoshift.const import DOMAIN
    from custom_components.thermoshift.diagnostics import async_get_config_entry_diagnostics

    AMS = ZoneInfo("Europe/Amsterdam")
    LIVING = "climate.living"
    STUDY = "climate.study"
    PRICE = "sensor.prices"
    DEC3 = [
        0.43, 0.42, 0.42, 0.41, 0.40, 0.40, 0.47, 0.81, 1.05, 1.02, 0.89, 0.84,
        0.86, 0.94, 1.05, 1.14, 1.19, 1.22, 1.23, 1.07, 0.82, 0.63, 0.54, 0.49,
    ]
    ENTRY = {
        "heat_source": "heat_pump",
        "price_entity": PRICE,
        "price_adapter": {"adapter": "dynamic_energy_prices"},
        "only_during_comfort": False,
        "zones": [{"climate_entity": LIVING}, {"climate_entity": STUDY}],
    }

    def local(day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, day, hour, minute, tzinfo=AMS)

    def set_thermostat(hass: HomeAssistant, entity_id: str, target: float) -> None:
        name = entity_id.split(".")[1].title()
        hass.states.async_set(
            entity_id, "heat", {"temperature": target, "target_temp_step": 0.5, "friendly_name": name}
        )

    @pytest.fixture
    async def env(hass: HomeAssistant, freezer):
        await hass.config.async_set_time_zone("Europe/Amsterdam")
        freezer.move_to(local(3, 17, 10))
        items = []
        for day in (3, 4):
            for hour, price in enumerate(DEC3):
                s = local(day, hour)
                items.append({"start_iso": s.isoformat(), "end_iso": (s + timedelta(hours=1)).isoformat(), "price": price})
        hass.states.async_set(PRICE, "1.22", {"unit_of_measurement": "EUR/kWh", "hourly_prices": items})
        set_thermostat(hass, LIVING, 21.0)
        set_thermostat(hass, STUDY, 21.0)
        calls = async_mock_service(hass, "climate", "set_temperature")
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY, title="Thermoshift")
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # The devices applied our writes.
        set_thermostat(hass, LIVING, 19.0)
        set_thermostat(hass, STUDY, 19.0)
        await hass.async_block_till_done()
        return entry, calls

    def eid(hass: HomeAssistant, entry, platform: str, suffix: str) -> str:
        entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{suffix}")
        assert entity_id is not None, suffix
        return entity_id

    async def tick(hass: HomeAssistant, freezer, moment: datetime) -> None:
        moment = moment + timedelta(seconds=5)
        freezer.move_to(moment)
        async_fire_time_changed(hass, moment)
        await hass.async_block_till_done()

    async def test_entities_during_a_peak(hass: HomeAssistant, env) -> None:
        entry, _ = env
        strategy = hass.states.get(eid(hass, entry, "sensor", "strategy"))
        assert strategy.state == "setback"
        assert datetime.fromisoformat(strategy.attributes["next_peak_start"]) == local(3, 17)
        plan = strategy.attributes["plan"]
        assert plan[0]["reason"] == "setback" and plan[0]["offset"] == -2.0
        peak = hass.states.get(eid(hass, entry, "binary_sensor", "peak_active"))
        assert peak.state == "on" and peak.attributes["peak_windows"]
        offset = hass.states.get(eid(hass, entry, "sensor", f"{LIVING}_offset"))
        assert float(offset.state) == -2.0
        assert offset.attributes["status"] == "setback" and offset.attributes["baseline"] == 21.0
        assert offset.entity_id == "sensor.thermoshift_living_offset"
        override = hass.states.get(eid(hass, entry, "binary_sensor", f"{LIVING}_override"))
        assert override.state == "off"
        assert hass.states.get(eid(hass, entry, "switch", "enabled")).state == "on"

    async def test_peak_ends_and_strategy_follows(hass: HomeAssistant, env, freezer) -> None:
        entry, _ = env
        await tick(hass, freezer, local(3, 19))
        assert hass.states.get(eid(hass, entry, "binary_sensor", "peak_active")).state == "off"
        assert hass.states.get(eid(hass, entry, "sensor", "strategy")).state == "recovery"

    async def test_switch_restores_and_resumes(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        switch = eid(hass, entry, "switch", "enabled")
        await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get(switch).state == "off"
        assert hass.states.get(eid(hass, entry, "sensor", "strategy")).state == "disabled"
        assert sorted(c.data["temperature"] for c in calls[-2:]) == [21.0, 21.0]
        set_thermostat(hass, LIVING, 21.0)
        set_thermostat(hass, STUDY, 21.0)
        await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
        await tick(hass, freezer, local(3, 17, 45))
        assert hass.states.get(switch).state == "on"
        assert sorted(c.data["temperature"] for c in calls[-2:]) == [19.0, 19.0]

    async def test_observe_only(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        switch = eid(hass, entry, "switch", "observe_only")
        assert hass.states.get(switch).state == "off"
        before = len(calls)
        await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
        await hass.async_block_till_done()
        # Its own setbacks are taken back, then it only watches.
        assert sorted(c.data["temperature"] for c in calls[before:]) == [21.0, 21.0]
        set_thermostat(hass, LIVING, 21.0)
        set_thermostat(hass, STUDY, 21.0)
        await hass.async_block_till_done()
        before = len(calls)
        await tick(hass, freezer, local(3, 17, 45))
        assert len(calls) == before
        offset = hass.states.get(eid(hass, entry, "sensor", f"{LIVING}_offset"))
        assert float(offset.state) == -2.0
        assert offset.attributes["observe_only"] is True
        assert offset.attributes["desired"] == 19.0 and offset.attributes["baseline"] == 21.0
        strategy = hass.states.get(eid(hass, entry, "sensor", "strategy"))
        assert strategy.state == "setback" and strategy.attributes["observe_only"] is True
        # A change by someone else is simply the new normal, not an override.
        set_thermostat(hass, LIVING, 19.0)
        await hass.async_block_till_done()
        offset = hass.states.get(eid(hass, entry, "sensor", f"{LIVING}_offset"))
        assert offset.attributes["baseline"] == 19.0 and offset.attributes["desired"] == 17.0
        assert hass.states.get(eid(hass, entry, "binary_sensor", f"{LIVING}_override")).state == "off"
        # Persisted across a reload, still without writing.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get(switch).state == "on"
        assert len(calls) == before
        # Disabled wins over observing.
        enabled = eid(hass, entry, "switch", "enabled")
        await hass.services.async_call("switch", "turn_off", {"entity_id": enabled}, blocking=True)
        await hass.async_block_till_done()
        offset = hass.states.get(eid(hass, entry, "sensor", f"{LIVING}_offset"))
        assert offset.attributes["status"] == "disabled" and float(offset.state) == 0.0
        # Control again: setbacks start from the current setpoints.
        await hass.services.async_call("switch", "turn_on", {"entity_id": enabled}, blocking=True)
        await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
        await tick(hass, freezer, local(3, 18, 30))
        assert {(c.data["entity_id"], c.data["temperature"]) for c in calls[before:]} == {
            (LIVING, 17.0), (STUDY, 19.0),
        }

    async def test_override_sensor(hass: HomeAssistant, env) -> None:
        entry, _ = env
        set_thermostat(hass, LIVING, 20.5)  # the user turns it up
        await hass.async_block_till_done()
        assert hass.states.get(eid(hass, entry, "binary_sensor", f"{LIVING}_override")).state == "on"
        assert hass.states.get(eid(hass, entry, "binary_sensor", f"{STUDY}_override")).state == "off"

    async def test_pause_and_resume_zone(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        await hass.services.async_call(
            DOMAIN, "pause_zone", {"entity_id": [STUDY], "duration": {"hours": 1}}, blocking=True
        )
        await hass.async_block_till_done()
        assert (calls[-1].data["entity_id"], calls[-1].data["temperature"]) == (STUDY, 21.0)
        offset = hass.states.get(eid(hass, entry, "sensor", f"{STUDY}_offset"))
        assert offset.attributes["status"] == "paused" and offset.attributes["paused_until"]
        set_thermostat(hass, STUDY, 21.0)
        await hass.services.async_call(DOMAIN, "resume_zone", {"entity_id": STUDY}, blocking=True)
        await hass.async_block_till_done()
        offset = hass.states.get(eid(hass, entry, "sensor", f"{STUDY}_offset"))
        # Resumed, but the setback waits for the rate limit (compressor protection).
        assert offset.attributes["status"] == "setback" and offset.attributes["waiting"] is True
        await tick(hass, freezer, local(3, 17, 45))
        assert (calls[-1].data["entity_id"], calls[-1].data["temperature"]) == (STUDY, 19.0)

    async def test_pause_expires(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        await hass.services.async_call(
            DOMAIN, "pause_zone", {"entity_id": [STUDY], "duration": {"minutes": 20}}, blocking=True
        )
        assert (calls[-1].data["entity_id"], calls[-1].data["temperature"]) == (STUDY, 21.0)
        set_thermostat(hass, STUDY, 21.0)
        await tick(hass, freezer, local(3, 17, 15))
        offset = hass.states.get(eid(hass, entry, "sensor", f"{STUDY}_offset"))
        assert offset.attributes["status"] == "paused"
        await tick(hass, freezer, local(3, 17, 45))
        offset = hass.states.get(eid(hass, entry, "sensor", f"{STUDY}_offset"))
        assert offset.attributes["status"] == "setback"
        assert (calls[-1].data["entity_id"], calls[-1].data["temperature"]) == (STUDY, 19.0)

    async def test_service_errors_and_replan(hass: HomeAssistant, env) -> None:
        entry, _ = env
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, "pause_zone", {"entity_id": "climate.other", "duration": {"hours": 1}}, blocking=True
            )
        before = entry.runtime_data.plan
        await hass.services.async_call(DOMAIN, "replan", {}, blocking=True)
        assert entry.runtime_data.plan is not before  # a new cycle ran

    async def test_removed_zone_entities_are_removed(hass: HomeAssistant, env) -> None:
        entry, _ = env
        registry = er.async_get(hass)
        study_offset = eid(hass, entry, "sensor", f"{STUDY}_offset")
        hass.config_entries.async_update_entry(entry, options={**ENTRY, "zones": [{"climate_entity": LIVING}]})
        await hass.async_block_till_done()
        assert registry.async_get(study_offset) is None
        assert eid(hass, entry, "sensor", f"{LIVING}_offset")

    async def test_pause_survives_reload(hass: HomeAssistant, env) -> None:
        entry, calls = env
        await hass.services.async_call(
            DOMAIN, "pause_zone", {"entity_id": [STUDY], "duration": {"hours": 2}}, blocking=True
        )
        set_thermostat(hass, STUDY, 21.0)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        offset = hass.states.get(eid(hass, entry, "sensor", f"{STUDY}_offset"))
        assert offset.attributes["status"] == "paused"
        assert hass.services.has_service(DOMAIN, "resume_zone")  # registered again

    async def test_peak_entities_keep_updating_while_disabled(hass: HomeAssistant, env, freezer) -> None:
        """Review finding: peak_active froze with the switch off."""
        entry, _ = env
        await entry.runtime_data.async_set_enabled(False)
        await hass.async_block_till_done()
        peak = eid(hass, entry, "binary_sensor", "peak_active")
        assert hass.states.get(peak).state == "on"
        await tick(hass, freezer, local(3, 19))
        assert hass.states.get(peak).state == "off"
        await tick(hass, freezer, local(4, 17, 15))  # tomorrow's peak was planned too
        assert hass.states.get(peak).state == "on"
        assert hass.states.get(eid(hass, entry, "sensor", "strategy")).state == "disabled"

    async def test_strategy_fallback_without_prices(hass: HomeAssistant, env, freezer) -> None:
        entry, _ = env
        hass.states.async_set(PRICE, "unavailable", {})
        await tick(hass, freezer, local(3, 23))  # past the decided window and its recovery
        assert hass.states.get(eid(hass, entry, "sensor", "strategy")).state == "fallback"

    async def test_services_follow_entries(hass: HomeAssistant, env) -> None:
        entry, _ = env
        other = MockConfigEntry(domain=DOMAIN, data={**ENTRY, "zones": [{"climate_entity": "climate.attic"}]})
        other.add_to_hass(hass)  # configured, never loaded
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN, "pause_zone", {"entity_id": "climate.attic", "duration": {"hours": 1}}, blocking=True
            )
        assert err.value.translation_key == "zone_not_loaded"
        with pytest.raises(vol.Invalid):  # too long
            await hass.services.async_call(
                DOMAIN, "pause_zone", {"entity_id": STUDY, "duration": {"days": 3000}}, blocking=True
            )
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert not hass.services.has_service(DOMAIN, "replan")

    async def test_zone_names_before_the_thermostat_has_loaded(hass: HomeAssistant, freezer) -> None:
        """Review finding: names fell back to the raw entity id after a restart.

        At startup the thermostat's state may not exist yet; the registries do.
        """
        from pytest_homeassistant_custom_component.common import MockConfigEntry as Mock

        await hass.config.async_set_time_zone("Europe/Amsterdam")
        freezer.move_to(local(3, 17, 10))
        async_mock_service(hass, "climate", "set_temperature")
        other = Mock(domain="other")
        other.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=other.entry_id, identifiers={("other", "trv1")}, name="Logeerkamer"
        )
        er.async_get(hass).async_get_or_create(
            "climate", "other", "trv1", suggested_object_id="guest_room", device_id=device.id,
            has_entity_name=True, original_name=None,
        )
        device2 = dr.async_get(hass).async_get_or_create(
            config_entry_id=other.entry_id, identifiers={("other", "trv2")}, name="Living room"
        )
        er.async_get(hass).async_get_or_create(
            "climate", "other", "trv2", suggested_object_id="living_room_thermostat", device_id=device2.id,
            has_entity_name=True, original_name="Thermostat",
        )
        zones = [
            {"climate_entity": "climate.guest_room"},
            {"climate_entity": "climate.attic_trv"},
            {"climate_entity": "climate.living_room_thermostat"},
        ]
        entry = MockConfigEntry(domain=DOMAIN, title="Thermoshift", data={**ENTRY, "zones": zones})
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        guest = hass.states.get(eid(hass, entry, "sensor", "climate.guest_room_offset"))
        assert guest.attributes["friendly_name"] == "Thermoshift Logeerkamer offset"
        attic = eid(hass, entry, "sensor", "climate.attic_trv_offset")
        assert attic == "sensor.thermoshift_attic_trv_offset"  # never the raw "climate_..." id
        living = hass.states.get(eid(hass, entry, "sensor", "climate.living_room_thermostat_offset"))
        assert living.attributes["friendly_name"] == "Thermoshift Living room Thermostat offset"

    async def test_diagnostics(hass: HomeAssistant, env) -> None:
        entry, _ = env
        result = await async_get_config_entry_diagnostics(hass, entry)
        text = json.dumps(result)  # the download must be JSON serialisable
        assert result["prices"]["reading"]["slots"] == 192 and result["prices"]["error"] is None
        assert result["prices"]["sensor"]["attributes"]["hourly_prices"]["length"] == 48
        living = result["zones"][LIVING]
        assert living["decision"]["status"] == "setback" and living["memory"]["baseline"] == 21.0
        assert living["thermostat"]["temperature"] == 19.0 and "friendly_name" not in text
        assert result["plan"]["peak_windows"] and result["plan"]["days"]

    async def test_diagnostics_of_an_unloaded_entry(hass: HomeAssistant, env) -> None:
        entry, _ = env
        assert await hass.config_entries.async_unload(entry.entry_id)
        result = await async_get_config_entry_diagnostics(hass, entry)
        json.dumps(result)
        assert result["entry"]["data"]["price_entity"] == PRICE and "zones" not in result

    # --- activity record ---------------------------------------------------------------

    async def test_activity_is_recorded_and_survives_a_reload(hass: HomeAssistant, env, freezer) -> None:
        entry, _ = env
        sensor = eid(hass, entry, "sensor", "activity")
        state = hass.states.get(sensor)
        assert state.entity_id == "sensor.thermoshift_activity"
        assert state.state == "2"
        today = state.attributes["today"]
        assert {e["zone"] for e in today} == {LIVING, STUDY}
        assert all(
            (e["status"], e["previous"], e["value"], e["observed"]) == ("setback", 21.0, 19.0, False)
            for e in today
        )
        assert state.attributes["days"][-1]["adjustments"] == 2
        # Peak time is counted between cycles (not across gaps such as a restart).
        for minute in (15, 30, 45):
            await tick(hass, freezer, local(3, 17, minute))
        assert hass.states.get(sensor).attributes["days"][-1]["peak_minutes"] == 35
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        state = hass.states.get(sensor)
        assert state.state == "2" and state.attributes["days"][-1]["peak_minutes"] == 35

    async def test_a_pending_restore_is_recorded_once(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        sensor = eid(hass, entry, "sensor", "activity")
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": eid(hass, entry, "switch", "enabled")}, blocking=True
        )
        await hass.async_block_till_done()
        restores = lambda: [e for e in hass.states.get(sensor).attributes["today"] if e["status"] == "restore"]  # noqa: E731
        assert len(restores()) == 2
        written = len(calls)
        await tick(hass, freezer, local(3, 17, 20))  # the devices haven't echoed: the restore is resent
        assert len(calls) > written
        assert len(restores()) == 2

    async def test_a_retry_after_a_failed_write_is_recorded(hass: HomeAssistant, env, freezer) -> None:
        from homeassistant.exceptions import HomeAssistantError

        entry, _ = env
        sensor = eid(hass, entry, "sensor", "activity")
        attempts = []

        async def flaky(call) -> None:
            attempts.append(call.data["entity_id"])
            if len(attempts) == 1:
                raise HomeAssistantError("cloud timeout")

        hass.services.async_register("climate", "set_temperature", flaky)
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": eid(hass, entry, "switch", "enabled")}, blocking=True
        )
        await hass.async_block_till_done()
        restored = lambda: [e["zone"] for e in hass.states.get(sensor).attributes["today"] if e["status"] == "restore"]  # noqa: E731
        assert len(restored()) == 1  # the failed one isn't recorded
        await tick(hass, freezer, local(3, 17, 15))  # retried after 5 minutes
        assert len(attempts) > 2  # the failed one is retried (the other, unechoed, is resent)
        assert sorted(restored()) == [LIVING, STUDY]  # once each, also the resent one

    async def test_adjustments_fire_events_for_the_logbook(hass: HomeAssistant, env, freezer) -> None:
        from homeassistant.core import Event

        from custom_components.thermoshift.const import EVENT_ADJUSTMENT
        from custom_components.thermoshift.logbook import async_describe_events

        events = []
        hass.bus.async_listen(EVENT_ADJUSTMENT, events.append)
        await tick(hass, freezer, local(3, 19))
        assert {e.data["entity_id"] for e in events} == {LIVING, STUDY}
        assert all((e.data["status"], e.data["value"], e.data["observed"]) == ("recovery", 19.5, False) for e in events)
        described = {}
        async_describe_events(hass, lambda domain, name, cb: described.update({(domain, name): cb}))
        describe = described[(DOMAIN, EVENT_ADJUSTMENT)]
        line = describe(events[0])
        assert line["name"] == "Thermoshift" and line["entity_id"] in (LIVING, STUDY)
        assert line["message"] == "set 19.5 °C (recovery, was 19.0 °C)"
        would = describe(Event(EVENT_ADJUSTMENT, {"entity_id": LIVING, "status": "setback", "previous": None, "value": 19.0, "observed": True}))
        assert would["message"] == "would set 19.0 °C (setback)"

    async def test_observed_changes_are_recorded_without_baseline_noise(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        sensor = eid(hass, entry, "sensor", "activity")
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": eid(hass, entry, "switch", "observe_only")}, blocking=True
        )
        await hass.async_block_till_done()
        set_thermostat(hass, LIVING, 21.0)
        set_thermostat(hass, STUDY, 21.0)
        await hass.async_block_till_done()
        today = hass.states.get(sensor).attributes["today"]
        assert [e["status"] for e in today if not e["observed"]] == ["setback", "setback", "restore", "restore"]
        count = len(today)
        # Someone else moves the setpoint: the baseline changes, the plan doesn't.
        set_thermostat(hass, LIVING, 20.0)
        await hass.async_block_till_done()
        await tick(hass, freezer, local(3, 17, 45))
        assert len(hass.states.get(sensor).attributes["today"]) == count
        # The plan moves on: what it asks for is recorded, nothing is set.
        written = len(calls)
        await tick(hass, freezer, local(3, 19))
        assert len(calls) == written
        observed = [e for e in hass.states.get(sensor).attributes["today"] if e["observed"]]
        assert {(e["zone"], e["status"]) for e in observed} == {(LIVING, "recovery"), (STUDY, "recovery")}
        assert {(e["zone"], e["previous"], e["value"]) for e in observed} == {(LIVING, 18.0, 18.5), (STUDY, 19.0, 19.5)}

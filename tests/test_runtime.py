"""Runtime against a real Home Assistant instance (needs the HA test harness).

``climate.set_temperature`` is mocked; tests move the fake thermostat state
themselves, the way a device would after a write.
"""

from __future__ import annotations

from tests.conftest import HAS_HA_FIXTURES, requires_ha

pytestmark = requires_ha

if HAS_HA_FIXTURES:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    import pytest
    from homeassistant.config_entries import ConfigEntryDisabler
    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.setup import async_setup_component
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
        async_mock_service,
    )

    from custom_components.thermoshift.const import DOMAIN
    from custom_components.thermoshift.controller import ZoneStatus

    AMS = ZoneInfo("Europe/Amsterdam")
    CLIMATE = "climate.living"
    CLIMATE2 = "climate.study"
    WINDOW = "binary_sensor.living_window"
    PRICE = "sensor.prices"
    DEC3 = [
        0.43, 0.42, 0.42, 0.41, 0.40, 0.40, 0.47, 0.81, 1.05, 1.02, 0.89, 0.84,
        0.86, 0.94, 1.05, 1.14, 1.19, 1.22, 1.23, 1.07, 0.82, 0.63, 0.54, 0.49,
    ]

    def local(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
        return datetime(2026, 12, day, hour, minute, second, tzinfo=AMS)

    def price_attributes() -> dict:
        items = []
        for day in (3, 4):
            for hour, price in enumerate(DEC3):
                start = local(day, hour)
                end = start + timedelta(hours=1)
                items.append({"start_iso": start.isoformat(), "end_iso": end.isoformat(), "price": price})
        return {"unit_of_measurement": "EUR/kWh", "hourly_prices": items}

    def set_thermostat(
        hass: HomeAssistant, target: float, mode: str = "heat", entity_id: str = CLIMATE, **attrs
    ) -> None:
        hass.states.async_set(
            entity_id, mode,
            {"temperature": target, "min_temp": 5, "max_temp": 30, "target_temp_step": 0.5, **attrs},
        )

    ENTRY_DATA = {
        "heat_source": "heat_pump",
        "price_entity": PRICE,
        "price_adapter": {"adapter": "dynamic_energy_prices"},
        "only_during_comfort": False,
        "zones": [{"climate_entity": CLIMATE}],
    }

    async def setup_entry(hass: HomeAssistant, freezer, data: dict = ENTRY_DATA, calls=None):
        await hass.config.async_set_time_zone("Europe/Amsterdam")
        freezer.move_to(local(3, 17, 10))
        hass.states.async_set(PRICE, "1.22", price_attributes())
        for zone in data["zones"]:
            set_thermostat(hass, 21.0, entity_id=zone["climate_entity"])
        if calls is None:
            calls = async_mock_service(hass, "climate", "set_temperature")
        entry = MockConfigEntry(domain=DOMAIN, data=data)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry, calls

    @pytest.fixture
    async def env(hass: HomeAssistant, freezer):
        return await setup_entry(hass, freezer)

    async def tick(hass: HomeAssistant, freezer, moment: datetime) -> None:
        freezer.move_to(moment)
        async_fire_time_changed(hass, moment)
        await hass.async_block_till_done()

    def written(calls) -> list[float]:
        return [call.data["temperature"] for call in calls]

    async def test_setback_during_peak(hass: HomeAssistant, env) -> None:
        entry, calls = env
        assert written(calls) == [19.0]
        assert calls[0].data["entity_id"] == CLIMATE
        runtime = entry.runtime_data
        assert runtime.decisions[CLIMATE].status is ZoneStatus.SETBACK
        assert runtime.plan.peak_active(local(3, 17, 10))

    async def test_gradual_recovery_after_peak(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        set_thermostat(hass, 19.0)  # device applied our write
        await hass.async_block_till_done()
        for hour, minute in [(19, 0), (19, 30), (20, 0), (20, 30), (21, 0)]:
            await tick(hass, freezer, local(3, hour, minute, 5))
            set_thermostat(hass, calls[-1].data["temperature"])
            await hass.async_block_till_done()
        assert written(calls) == [19.0, 19.5, 20.0, 20.5, 21.0]

    async def test_manual_override_is_respected(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        freezer.move_to(local(3, 17, 40))
        set_thermostat(hass, 20.5)  # the user turns it up
        await hass.async_block_till_done()
        assert entry.runtime_data.decisions[CLIMATE].status is ZoneStatus.OVERRIDE
        for hour in (18, 19, 20, 21, 22):
            await tick(hass, freezer, local(3, hour, 0, 5))
        assert written(calls) == [19.0]  # never restored over the user's value
        assert entry.runtime_data.zones[CLIMATE].memory.baseline == 20.5

    async def test_zone_turned_off_is_left_alone(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        set_thermostat(hass, 19.0, mode="off")
        await tick(hass, freezer, local(3, 19, 30, 5))
        assert written(calls) == [19.0]
        assert entry.runtime_data.decisions[CLIMATE].status is ZoneStatus.INACTIVE
        # Back on, still at our setback: recovery continues from there.
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        assert entry.runtime_data.decisions[CLIMATE].status is ZoneStatus.RECOVERY
        assert written(calls) == [19.0, 19.5]
        assert entry.runtime_data.zones[CLIMATE].memory.baseline == 21.0

    async def test_late_echo_is_not_an_override(hass: HomeAssistant, env, freezer) -> None:
        """Review finding: a device reporting our write late paused the zone for good."""
        entry, calls = env
        # The device keeps showing 21 for a while (cloud polling).
        await tick(hass, freezer, local(3, 17, 15, 5))
        await tick(hass, freezer, local(3, 17, 30, 5))
        assert entry.runtime_data.decisions[CLIMATE].status is ZoneStatus.SETBACK
        await tick(hass, freezer, local(3, 17, 45, 5))
        assert written(calls) == [19.0, 19.0]  # retried after the rate limit
        freezer.move_to(local(3, 17, 50))
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        assert entry.runtime_data.decisions[CLIMATE].status is ZoneStatus.SETBACK
        assert entry.runtime_data.zones[CLIMATE].memory.baseline == 21.0

    async def test_irrelevant_attribute_changes_do_not_replan(hass: HomeAssistant, env) -> None:
        entry, calls = env
        runtime = entry.runtime_data
        set_thermostat(hass, 19.0, current_temperature=20.3)
        await hass.async_block_till_done()
        plan = runtime.plan
        set_thermostat(hass, 19.0, current_temperature=20.1)
        await hass.async_block_till_done()
        assert runtime.plan is plan

    async def test_price_outage_keeps_setback_then_raises_issue(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        freezer.move_to(local(3, 17, 30, 5))
        hass.states.async_set(PRICE, "unavailable", {})
        await tick(hass, freezer, local(3, 17, 30, 5))
        # The decided window continues; no premature restore.
        assert written(calls) == [19.0]
        assert entry.runtime_data.decisions[CLIMATE].status is ZoneStatus.SETBACK
        registry = ir.async_get(hass)
        assert registry.async_get_issue(DOMAIN, f"prices_unavailable_{entry.entry_id}") is None
        await tick(hass, freezer, local(3, 17, 45, 5))
        assert registry.async_get_issue(DOMAIN, f"prices_unavailable_{entry.entry_id}") is not None
        # Prices are back: the issue goes away.
        hass.states.async_set(PRICE, "1.22", price_attributes())
        await hass.async_block_till_done()
        assert registry.async_get_issue(DOMAIN, f"prices_unavailable_{entry.entry_id}") is None

    async def test_disable_restores_and_enable_resumes(hass: HomeAssistant, env, freezer) -> None:
        entry, calls = env
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        await entry.runtime_data.async_set_enabled(False)
        await hass.async_block_till_done()
        assert written(calls) == [19.0, 21.0]
        assert entry.runtime_data.decisions[CLIMATE].status is ZoneStatus.DISABLED
        set_thermostat(hass, 21.0)
        await hass.async_block_till_done()
        await entry.runtime_data.async_set_enabled(True)
        await tick(hass, freezer, local(3, 18, 0, 5))
        assert written(calls) == [19.0, 21.0, 19.0]

    async def test_reload_continues_without_restore(hass: HomeAssistant, env) -> None:
        """Review finding: an options change mid-peak jumped 19 -> 21 and back."""
        entry, calls = env
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        hass.config_entries.async_update_entry(entry, options={"setback_delta": 1.5})
        await hass.async_block_till_done()
        runtime = entry.runtime_data
        assert runtime.config.planner.setback_delta == 1.5
        assert written(calls) == [19.0]  # no restore, and the 19.5 is rate-limited
        assert runtime.zones[CLIMATE].memory.baseline == 21.0
        assert runtime.decisions[CLIMATE].desired == 19.5

    async def test_disable_entry_restores_every_zone(hass: HomeAssistant, freezer) -> None:
        data = {**ENTRY_DATA, "zones": [
            {"climate_entity": CLIMATE, "window_entity": WINDOW},
            {"climate_entity": CLIMATE2},
        ]}
        hass.states.async_set(WINDOW, "off")
        entry, calls = await setup_entry(hass, freezer, data)
        assert sorted(written(calls)) == [19.0, 19.0]
        set_thermostat(hass, 19.0)
        set_thermostat(hass, 19.0, entity_id=CLIMATE2)
        hass.states.async_set(WINDOW, "on")  # window open: zone inactive, still ours
        await hass.async_block_till_done()
        await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
        restored = {call.data["entity_id"]: call.data["temperature"] for call in calls[2:]}
        assert restored == {CLIMATE: 21.0, CLIMATE2: 21.0}

    async def test_remove_entry_restores_and_deletes_store(hass: HomeAssistant, env, hass_storage) -> None:
        entry, calls = env
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert written(calls) == [19.0, 21.0]
        assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage

    async def test_failing_zone_does_not_stop_others(hass: HomeAssistant, freezer) -> None:
        calls: list[ServiceCall] = []

        async def handler(call: ServiceCall) -> None:
            if call.data["entity_id"] == CLIMATE:
                raise HomeAssistantError("device offline")
            calls.append(call)

        hass.services.async_register("climate", "set_temperature", handler)
        data = {**ENTRY_DATA, "zones": [{"climate_entity": CLIMATE}, {"climate_entity": CLIMATE2}]}
        entry, _ = await setup_entry(hass, freezer, data, calls=calls)
        assert [(c.data["entity_id"], c.data["temperature"]) for c in calls] == [(CLIMATE2, 19.0)]
        runtime = entry.runtime_data
        memory = runtime.zones[CLIMATE].memory
        # Pending (the device may still apply it), but the rate limit didn't start.
        assert memory.last_written == 19.0 and memory.write_from == 21.0
        assert memory.last_write_at is None
        # A state event right after does not hammer the failing device.
        set_thermostat(hass, 21.0, current_temperature=20.0)
        set_thermostat(hass, 20.9)
        set_thermostat(hass, 21.0)
        await hass.async_block_till_done()
        assert len(calls) == 1

    @pytest.mark.parametrize("expected_lingering_timers", [True])  # the schedule entity's own timers
    @pytest.mark.parametrize(("end_hour", "expected"), [(24, [19.0]), (16, [])])
    async def test_schedule_limits_setbacks_to_comfort_hours(
        hass: HomeAssistant, freezer, end_hour: int, expected: list[float]
    ) -> None:
        comfort_end = f"{end_hour:02d}:00:00"
        await hass.config.async_set_time_zone("Europe/Amsterdam")
        freezer.move_to(local(3, 17, 10))
        days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        assert await async_setup_component(hass, "schedule", {"schedule": {
            "comfort": {"name": "Comfort", **{d: [{"from": "07:00:00", "to": comfort_end}] for d in days}},
        }})
        data = {**ENTRY_DATA, "only_during_comfort": True, "schedule_entity": "schedule.comfort"}
        entry, calls = await setup_entry(hass, freezer, data)
        assert written(calls) == expected
        peaks = entry.runtime_data.plan.peak_windows
        assert peaks
        for window in peaks:
            start, end = window.start.astimezone(AMS), window.end.astimezone(AMS)
            midnight = start.replace(hour=0, minute=0)
            assert start.hour >= 7 and end - midnight <= timedelta(hours=end_hour)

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
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
        async_mock_service,
    )

    from custom_components.thermoshift.const import DOMAIN
    from custom_components.thermoshift.controller import ZoneStatus

    AMS = ZoneInfo("Europe/Amsterdam")
    CLIMATE = "climate.living"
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

    def set_thermostat(hass: HomeAssistant, target: float, mode: str = "heat") -> None:
        hass.states.async_set(
            CLIMATE, mode,
            {"temperature": target, "min_temp": 5, "max_temp": 30, "target_temp_step": 0.5},
        )

    ENTRY_DATA = {
        "heat_source": "heat_pump",
        "price_entity": PRICE,
        "price_adapter": {"adapter": "dynamic_energy_prices"},
        "only_during_comfort": False,
        "zones": [{"climate_entity": CLIMATE}],
    }

    @pytest.fixture
    async def env(hass: HomeAssistant, freezer):
        await hass.config.async_set_time_zone("Europe/Amsterdam")
        freezer.move_to(local(3, 17, 10))
        hass.states.async_set(PRICE, "1.22", price_attributes())
        set_thermostat(hass, 21.0)
        calls = async_mock_service(hass, "climate", "set_temperature")
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry, calls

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

    async def test_unload_restores_but_keeps_enabled(hass: HomeAssistant, env) -> None:
        entry, calls = env
        set_thermostat(hass, 19.0)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert written(calls) == [19.0, 21.0]
        set_thermostat(hass, 21.0)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.enabled is True

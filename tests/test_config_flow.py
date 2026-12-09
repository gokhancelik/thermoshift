"""Config and options flows (need the real HA harness)."""

from __future__ import annotations

from tests.conftest import HAS_HA_FIXTURES, requires_ha

pytestmark = requires_ha

if HAS_HA_FIXTURES:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    import pytest
    from homeassistant import config_entries
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResultType
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
        async_mock_service,
    )

    from custom_components.thermoshift.const import DOMAIN

    AMS = ZoneInfo("Europe/Amsterdam")
    PRICE = "sensor.prices"
    CUSTOM = "sensor.custom_prices"
    LIVING = "climate.living"
    STUDY = "climate.study"

    def local(day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, day, hour, minute, tzinfo=AMS)

    def hourly(key_start: str = "start_iso", key_price: str = "price", end: bool = True) -> list[dict]:
        items = []
        for i in range(48):
            start = local(3, 0) + timedelta(hours=i)
            item = {key_start: start.isoformat(), key_price: round(0.3 + 0.01 * (i % 24), 3)}
            if end:
                item["end_iso"] = (start + timedelta(hours=1)).isoformat()
            items.append(item)
        return items

    @pytest.fixture
    async def env(hass: HomeAssistant, freezer):
        await hass.config.async_set_time_zone("Europe/Amsterdam")
        freezer.move_to(local(3, 17, 10))
        hass.states.async_set(PRICE, "0.47", {"unit_of_measurement": "EUR/kWh", "hourly_prices": hourly()})
        hass.states.async_set(CUSTOM, "0.47", {"data": hourly("ts", "eur", end=False)})
        for entity_id in (LIVING, STUDY):
            hass.states.async_set(entity_id, "heat", {"temperature": 21.0, "target_temp_step": 0.5})
        hass.states.async_set("climate.range_only", "heat_cool", {"target_temp_low": 18, "target_temp_high": 24})
        hass.states.async_set("climate.heat_pump", "heat", {"temperature": -4, "min_temp": -10, "max_temp": 10})
        return async_mock_service(hass, "climate", "set_temperature")

    async def start(hass: HomeAssistant):
        return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})

    async def choose(hass: HomeAssistant, result, option: str):
        assert result["type"] is FlowResultType.MENU
        return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": option})

    async def to_zone_step(hass: HomeAssistant):
        result = await start(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"price_entity": PRICE})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["step_id"] == "zone"
        return result

    # --- setup ----------------------------------------------------------------------

    async def test_full_setup_with_two_zones(hass: HomeAssistant, env) -> None:
        result = await start(hass)
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"price_entity": PRICE})
        assert result["step_id"] == "price_confirm"
        placeholders = result["description_placeholders"]
        assert placeholders["adapter"] == "dynamic_energy_prices"
        assert placeholders["hours_ahead"] == "31"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["step_id"] == "inputs"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"weather_entity": "weather.home"}
        )
        assert result["step_id"] == "zone"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"climate_entity": LIVING, "emitter_type": "underfloor", "min_temp": 18,
             "max_preheat_delta": 1.0, "excluded": False},
        )
        result = await choose(hass, result, "zone")
        assert result["step_id"] == "zone" and not result.get("errors")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"climate_entity": STUDY, "emitter_type": "radiators", "min_temp": 17,
             "max_preheat_delta": 1.5, "excluded": False, "window_entity": "binary_sensor.w"},
        )
        result = await choose(hass, result, "finish")
        assert result["type"] is FlowResultType.CREATE_ENTRY
        data = result["data"]
        assert data["heat_source"] == "heat_pump"
        assert data["price_entity"] == PRICE
        assert data["price_adapter"] == {"adapter": "dynamic_energy_prices"}
        assert data["weather_entity"] == "weather.home" and "schedule_entity" not in data
        assert [z["climate_entity"] for z in data["zones"]] == [LIVING, STUDY]
        assert data["zones"][0]["emitter_type"] == "underfloor"
        assert data["zones"][1]["window_entity"] == "binary_sensor.w"
        await hass.async_block_till_done()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert entry.state is config_entries.ConfigEntryState.LOADED

    @pytest.mark.parametrize(
        ("state", "attributes", "error"),
        [
            ("0.31", {"unit_of_measurement": "EUR/kWh"}, "current_price_only"),
            ("unavailable", {}, "sensor_unavailable"),
            ("on", {"foo": "bar"}, "no_price_list"),
        ],
    )
    async def test_price_errors(hass: HomeAssistant, env, state, attributes, error) -> None:
        hass.states.async_set("sensor.bad", state, attributes)
        result = await start(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"price_entity": "sensor.bad"})
        assert result["step_id"] == "user" and result["errors"] == {"base": error}

    async def test_manual_mapping(hass: HomeAssistant, env) -> None:
        result = await start(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"price_entity": CUSTOM})
        assert result["step_id"] == "price_manual"
        bad = {"attribute": "data", "start_key": "nope", "price_key": "eur", "unit": "eur_kwh"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], bad)
        assert result["step_id"] == "price_manual" and result["errors"]
        good = {"attribute": "data", "start_key": "ts", "price_key": "eur", "unit": "eur_kwh"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], good)
        assert result["step_id"] == "price_confirm"
        assert result["description_placeholders"]["adapter"] == "generic_list"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"climate_entity": LIVING})
        result = await choose(hass, result, "finish")
        assert result["type"] is FlowResultType.CREATE_ENTRY
        adapter = result["data"]["price_adapter"]
        assert adapter["adapter"] == "generic_list" and adapter["start_key"] == "ts"
        assert adapter["unit"] == "EUR/kWh" and adapter["attributes"] == ["data"]

    async def test_zone_errors(hass: HomeAssistant, env) -> None:
        MockConfigEntry(domain=DOMAIN, data={"zones": [{"climate_entity": STUDY}]}).add_to_hass(hass)
        result = await to_zone_step(hass)
        for entity_id, error in [
            (STUDY, "zone_in_use"),
            ("climate.missing", "entity_not_found"),
        ]:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"climate_entity": entity_id}
            )
            assert result["errors"] == {"base": error}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": LIVING}
        )
        result = await choose(hass, result, "zone")
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"climate_entity": LIVING})
        assert result["errors"] == {"base": "zone_duplicate"}

    # --- options ------------------------------------------------------------------------

    ENTRY = {
        "heat_source": "heat_pump",
        "price_entity": PRICE,
        "price_adapter": {"adapter": "dynamic_energy_prices"},
        "only_during_comfort": False,
        "zones": [{"climate_entity": LIVING}, {"climate_entity": STUDY}],
    }

    async def options(hass: HomeAssistant, entry, step: str):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.MENU
        return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})

    @pytest.fixture
    async def entry(hass: HomeAssistant, env):
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    async def test_options_planner(hass: HomeAssistant, entry) -> None:
        result = await options(hass, entry, "planner")
        assert result["step_id"] == "planner"
        form = {
            "setback_delta": 1.5, "peak_hours_per_day": 1.5, "contiguous": True,
            "only_during_comfort": False, "min_price_difference": 0.03,
            "recovery_interval_minutes": "60", "recovery_step": 0.5,
            "preheat_before_peak": False, "preheat_delta": 0.5, "preheat_minutes": 60,
        }
        result = await hass.config_entries.options.async_configure(result["flow_id"], form)
        assert result["errors"] == {"base": "invalid_planner_options"}
        assert "multiple" in result["description_placeholders"]["error"]
        form["peak_hours_per_day"] = 2
        result = await hass.config_entries.options.async_configure(result["flow_id"], form)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        runtime = entry.runtime_data
        assert runtime.config.planner.setback_delta == 1.5
        assert runtime.config.planner.recovery_interval == timedelta(minutes=60)
        assert len(runtime.config.zones) == 2  # zones kept

    async def test_options_inputs_can_be_cleared(hass: HomeAssistant, entry) -> None:
        result = await options(hass, entry, "inputs")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"schedule_entity": "schedule.comfort"}
        )
        await hass.async_block_till_done()
        assert entry.runtime_data.config.schedule_entity == "schedule.comfort"
        result = await options(hass, entry, "inputs")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
        assert entry.runtime_data.config.schedule_entity is None

    async def test_options_change_price_sensor(hass: HomeAssistant, entry) -> None:
        result = await options(hass, entry, "price")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"price_entity": CUSTOM})
        assert result["step_id"] == "price_manual"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"attribute": "data", "start_key": "ts", "price_key": "eur", "unit": "eur_kwh"}
        )
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert entry.runtime_data.config.price_entity == CUSTOM
        assert entry.runtime_data.plan is not None and entry.runtime_data.plan.steps

    async def test_options_zones(hass: HomeAssistant, entry) -> None:
        hass.states.async_set("climate.bedroom", "heat", {"temperature": 19.0})
        result = await options(hass, entry, "add_zone")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"climate_entity": LIVING})
        assert result["errors"] == {"base": "zone_duplicate"}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"climate_entity": "climate.bedroom", "min_temp": 16}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert [z.climate_entity for z in entry.runtime_data.config.zones] == [LIVING, STUDY, "climate.bedroom"]

        result = await options(hass, entry, "edit_zone")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"zone": "1"})
        assert result["step_id"] == "zone_settings"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"climate_entity": STUDY, "emitter_type": "underfloor", "excluded": True}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        study = entry.runtime_data.config.zones[1]
        assert study.emitter_type == "underfloor" and study.settings.excluded

        result = await options(hass, entry, "remove_zones")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"zones": ["0", "1", "2"]})
        assert result["errors"] == {"base": "no_zones_left"}
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"zones": ["0", "2"]})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert [z.climate_entity for z in entry.runtime_data.config.zones] == [STUDY]

    async def test_removed_zone_is_restored(hass: HomeAssistant, env, freezer) -> None:
        calls = env
        prices = [
            0.43, 0.42, 0.42, 0.41, 0.40, 0.40, 0.47, 0.81, 1.05, 1.02, 0.89, 0.84,
            0.86, 0.94, 1.05, 1.14, 1.19, 1.22, 1.23, 1.07, 0.82, 0.63, 0.54, 0.49,
        ]
        items = []
        for day in (3, 4):
            for hour, price in enumerate(prices):
                s = local(day, hour)
                items.append({"start_iso": s.isoformat(), "end_iso": (s + timedelta(hours=1)).isoformat(), "price": price})
        hass.states.async_set(PRICE, "1.22", {"unit_of_measurement": "EUR/kWh", "hourly_prices": items})
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert sorted(c.data["entity_id"] for c in calls) == [LIVING, STUDY]
        for entity_id in (LIVING, STUDY):
            hass.states.async_set(entity_id, "heat", {"temperature": 19.0, "target_temp_step": 0.5})
        await hass.async_block_till_done()
        result = await options(hass, entry, "remove_zones")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"zones": ["1"]})
        await hass.async_block_till_done()
        assert (calls[-1].data["entity_id"], calls[-1].data["temperature"]) == (STUDY, 21.0)
        assert len(calls) == 3  # the living room keeps its setback, no restore
        recorded = entry.runtime_data.activity.entries
        assert [(e.zone, e.status, e.value) for e in recorded if e.status == "restore"] == [(STUDY, "restore", 21.0)]

    async def test_zone_menu_finish_or_back_out(hass: HomeAssistant, env) -> None:
        """An unwanted "add another" must not force the user to close the dialog."""
        result = await to_zone_step(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"climate_entity": LIVING})
        assert result["type"] is FlowResultType.MENU and result["step_id"] == "zone_menu"
        assert result["menu_options"] == ["finish", "finish_observe", "zone"]
        assert result["description_placeholders"]["zones"] == f"- {LIVING}"
        result = await choose(hass, result, "zone")  # chosen by mistake
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["step_id"] == "zone_menu"  # back, nothing lost
        result = await choose(hass, result, "finish")
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert [z["climate_entity"] for z in result["data"]["zones"]] == [LIVING]

    async def test_list_without_unit_goes_to_mapping(hass: HomeAssistant, env) -> None:
        hass.states.async_set("sensor.no_unit", "0.4", {"prices": hourly("start", "price", end=False)})
        result = await start(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"price_entity": "sensor.no_unit"})
        assert result["step_id"] == "price_manual"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"attribute": "prices", "start_key": "start", "price_key": "price", "unit": "eur_kwh"}
        )
        assert result["step_id"] == "price_confirm"

    async def test_input_from_setup_can_be_cleared(hass: HomeAssistant, env) -> None:
        """Review finding: entry.data brought back a cleared input."""
        entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY, "schedule_entity": "schedule.comfort"})
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.config.schedule_entity == "schedule.comfort"
        result = await options(hass, entry, "inputs")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
        assert entry.runtime_data.config.schedule_entity is None

    async def test_removed_zone_restored_when_back_online(hass: HomeAssistant, env, freezer) -> None:
        """Review finding: a failed one-shot restore left the zone at the setback."""
        calls = env
        prices = [0.4] * 17 + [1.2, 1.3] + [0.4] * 5
        items = []
        for day in (3, 4):
            for hour, price in enumerate(prices):
                s = local(day, hour)
                items.append({"start_iso": s.isoformat(), "end_iso": (s + timedelta(hours=1)).isoformat(), "price": price})
        hass.states.async_set(PRICE, "1.2", {"unit_of_measurement": "EUR/kWh", "hourly_prices": items})
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        for entity_id in (LIVING, STUDY):
            hass.states.async_set(entity_id, "heat", {"temperature": 19.0, "target_temp_step": 0.5})
        hass.states.async_set(STUDY, "unavailable", {})
        await hass.async_block_till_done()
        result = await options(hass, entry, "remove_zones")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"zones": ["1"]})
        await hass.async_block_till_done()
        assert all(c.data["entity_id"] != STUDY or c.data["temperature"] == 19.0 for c in calls)
        # Still pending after another reload (persisted).
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set(STUDY, "heat", {"temperature": 19.0, "target_temp_step": 0.5})
        moment = local(3, 17, 30) + timedelta(seconds=5)
        freezer.move_to(moment)
        async_fire_time_changed(hass, moment)
        await hass.async_block_till_done()
        assert (calls[-1].data["entity_id"], calls[-1].data["temperature"]) == (STUDY, 21.0)

    async def test_odd_thermostat_needs_confirmation(hass: HomeAssistant, env) -> None:
        """Heuristics warn (curve shift, flow temperature, off, offline); the user decides."""
        result = await to_zone_step(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": "climate.heat_pump"}
        )
        assert result["step_id"] == "zone_confirm"
        assert result["errors"] == {"base": "not_room_thermostat"}
        # Not confirmed: back to the zone form, nothing added.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"confirm": False})
        assert result["step_id"] == "zone"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": "climate.range_only"}
        )
        assert result["errors"] == {"base": "no_target_temperature"}
        # A floor-sensor thermostat with a high maximum: confirmed and added.
        hass.states.async_set("climate.floor", "heat", {"temperature": 22, "max_temp": 45})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"confirm": False})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": "climate.floor", "emitter_type": "underfloor"}
        )
        assert result["step_id"] == "zone_confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"confirm": True})
        result = await choose(hass, result, "finish")
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"]["zones"][0]["climate_entity"] == "climate.floor"

    async def test_finish_in_observe_only_mode_never_writes(hass: HomeAssistant, env) -> None:
        calls = env
        prices = hourly()
        for item in prices:
            if datetime.fromisoformat(item["start_iso"]).hour in (17, 18):
                item["price"] = 1.5  # set up in the middle of a peak
        hass.states.async_set(PRICE, "1.5", {"unit_of_measurement": "EUR/kWh", "hourly_prices": prices})
        result = await to_zone_step(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"climate_entity": LIVING})
        result = await choose(hass, result, "finish_observe")
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert entry.runtime_data.observe_only is True
        assert entry.runtime_data.decisions[LIVING].offset == -2.0
        assert not calls
        # The switch's state wins over the setup choice after a reload.
        await entry.runtime_data.async_set_observe_only(False)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.observe_only is False

    async def test_declined_odd_thermostat_can_still_go_back(hass: HomeAssistant, env) -> None:
        hass.states.async_set(LIVING, "heat", {"temperature": 21.0, "friendly_name": "Living room"})
        result = await to_zone_step(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"climate_entity": LIVING})
        assert result["description_placeholders"]["zones"] == "- Living room"
        result = await choose(hass, result, "zone")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": "climate.heat_pump"}
        )
        assert result["step_id"] == "zone_confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"confirm": False})
        assert result["step_id"] == "zone"
        # The thermostat field was cleared: back to the menu with the first zone intact.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        result = await choose(hass, result, "finish")
        assert [z["climate_entity"] for z in result["data"]["zones"]] == [LIVING]

    async def test_fahrenheit_instance_is_refused(hass: HomeAssistant) -> None:
        from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

        hass.config.units = US_CUSTOMARY_SYSTEM
        result = await start(hass)
        assert result["type"] is FlowResultType.ABORT and result["reason"] == "celsius_only"

    async def test_edit_zone_while_thermostat_offline(hass: HomeAssistant, entry) -> None:
        """Review finding: an offline/off thermostat blocked editing its zone."""
        hass.states.async_set(STUDY, "unavailable", {})
        result = await options(hass, entry, "edit_zone")
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"zone": "1"})
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"climate_entity": STUDY, "min_temp": 16}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert entry.runtime_data.config.zones[1].settings.min_temp == 16.0

    async def test_options_add_zone_confirm(hass: HomeAssistant, entry) -> None:
        hass.states.async_set("climate.bedroom", "off", {"temperature": None})
        result = await options(hass, entry, "add_zone")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"climate_entity": "climate.bedroom"}
        )
        assert result["step_id"] == "zone_confirm" and result["errors"] == {"base": "climate_off"}
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"confirm": True})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert [z.climate_entity for z in entry.runtime_data.config.zones] == [LIVING, STUDY, "climate.bedroom"]

    async def test_removed_zone_now_controlled_elsewhere_is_left_alone(hass: HomeAssistant, env, freezer) -> None:
        """Review finding: two entries touched one thermostat after it moved."""
        calls = env
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        runtime = entry.runtime_data
        runtime.zones[STUDY].memory.baseline = 21.0
        runtime.zones[STUDY].memory.last_written = 19.0
        hass.states.async_set(STUDY, "unavailable", {})
        await hass.async_block_till_done()
        result = await options(hass, entry, "remove_zones")
        await hass.config_entries.options.async_configure(result["flow_id"], {"zones": ["1"]})
        await hass.async_block_till_done()
        assert STUDY in entry.runtime_data._removed
        MockConfigEntry(domain=DOMAIN, data={"zones": [{"climate_entity": STUDY}]}).add_to_hass(hass)
        hass.states.async_set(STUDY, "heat", {"temperature": 19.0})
        before = len(calls)
        moment = local(3, 17, 30) + timedelta(seconds=5)
        freezer.move_to(moment)
        async_fire_time_changed(hass, moment)
        await hass.async_block_till_done()
        assert all(c.data["entity_id"] != STUDY for c in calls[before:])
        assert STUDY not in entry.runtime_data._removed

"""Setup / unload tests (need the real HA harness)."""

from __future__ import annotations

from tests.conftest import HAS_HA_FIXTURES, requires_ha

pytestmark = requires_ha

if HAS_HA_FIXTURES:
    from homeassistant import config_entries
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResultType
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.thermoshift.const import DOMAIN

    async def test_config_flow_creates_entry(hass: HomeAssistant) -> None:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"] == {"heat_source": "heat_pump"}

    async def test_setup_and_unload(hass: HomeAssistant) -> None:
        entry = MockConfigEntry(domain=DOMAIN, data={"heat_source": "heat_pump"})
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is config_entries.ConfigEntryState.LOADED

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is config_entries.ConfigEntryState.NOT_LOADED

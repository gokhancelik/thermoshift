"""Config flow for Thermoshift.

Phase 0 placeholder: a single confirmation step. Phase 1 replaces it with
the price sensor / weather / zone steps.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from .const import CONF_HEAT_SOURCE, DEFAULT_HEAT_SOURCE, DOMAIN, NAME


class SmartHeatingBalanceConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Thermoshift."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm setup."""
        if user_input is not None:
            return self.async_create_entry(
                title=NAME, data={CONF_HEAT_SOURCE: DEFAULT_HEAT_SOURCE}
            )
        return self.async_show_form(step_id="user")

"""Constants for Thermoshift."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "thermoshift"
NAME: Final = "Thermoshift"
EVENT_ADJUSTMENT: Final = "thermoshift_adjustment"  # fired for every adjustment

# Heat source. The MVP only supports a full-electric heat pump; the config
# value is stored anyway so hybrid / gas boiler can be added without a
# config-entry migration (Phase 6).
CONF_HEAT_SOURCE: Final = "heat_source"
HEAT_SOURCE_HEAT_PUMP: Final = "heat_pump"
# Chosen at the end of setup; the switch's stored state takes over afterwards.
CONF_START_OBSERVE_ONLY: Final = "start_observe_only"
DEFAULT_HEAT_SOURCE: Final = HEAT_SOURCE_HEAT_PUMP

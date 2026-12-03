"""Price-source errors. ``code`` doubles as the config-flow error key."""

from __future__ import annotations

UNSUPPORTED_UNIT = "unsupported_unit"
CURRENT_PRICE_ONLY = "current_price_only"
NO_PRICE_LIST = "no_price_list"
INVALID_PRICE_DATA = "invalid_price_data"
# Transient: the sensor is unavailable/unknown. Runtime keeps the last plan
# (until it goes stale) instead of treating this as a misconfiguration.
SENSOR_UNAVAILABLE = "sensor_unavailable"

UNAVAILABLE_STATES = frozenset({"unavailable", "unknown"})


class PriceSourceError(Exception):
    """A price sensor cannot be used for planning."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

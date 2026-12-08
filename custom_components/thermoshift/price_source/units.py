"""Price unit conversion to EUR/kWh."""

from __future__ import annotations

from .errors import UNSUPPORTED_UNIT, PriceSourceError

# Keys are normalised: lower case, no spaces, "€" spelled "eur".
_FACTORS: dict[str, float] = {
    "eur/kwh": 1.0,
    "eur/mwh": 0.001,
    "ct/kwh": 0.01,
    "c/kwh": 0.01,
    "cent/kwh": 0.01,
    "cents/kwh": 0.01,
    "eurocent/kwh": 0.01,
}

SUPPORTED_UNITS = ("EUR/kWh", "EUR/MWh", "ct/kWh")


def _normalise(unit: str) -> str:
    return unit.replace(" ", "").replace("€", "eur").lower()


def factor_to_eur_per_kwh(unit: str | None) -> float:
    """Return the multiplier that converts ``unit`` to EUR/kWh.

    Unknown or missing units raise instead of being guessed: a wrong factor
    of 1000 would silently wreck every decision downstream.
    """
    if not unit or not isinstance(unit, str):
        raise PriceSourceError(UNSUPPORTED_UNIT, "price sensor has no unit")
    factor = _FACTORS.get(_normalise(unit))
    if factor is None:
        raise PriceSourceError(
            UNSUPPORTED_UNIT,
            f"unsupported price unit {unit!r}; prices must be in euro: "
            f"{', '.join(SUPPORTED_UNITS)}",
        )
    return factor

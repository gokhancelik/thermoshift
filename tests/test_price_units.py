"""Unit conversion to EUR/kWh."""

from __future__ import annotations

import pytest

from custom_components.thermoshift.price_source import UNSUPPORTED_UNIT, PriceSourceError
from custom_components.thermoshift.price_source.units import factor_to_eur_per_kwh


@pytest.mark.parametrize(
    ("unit", "factor"),
    [
        ("EUR/kWh", 1.0),
        ("€/kWh", 1.0),
        ("EUR / kWh", 1.0),
        ("EUR/MWh", 0.001),
        ("€/MWh", 0.001),
        ("ct/kWh", 0.01),
        ("c/kWh", 0.01),
        ("cent/kWh", 0.01),
    ],
)
def test_known_units(unit: str, factor: float) -> None:
    assert factor_to_eur_per_kwh(unit) == factor


@pytest.mark.parametrize("unit", [None, "", "EUR/m³", "SEK/kWh", "kWh", "EUR"])
def test_unknown_units_are_rejected(unit: str | None) -> None:
    with pytest.raises(PriceSourceError) as err:
        factor_to_eur_per_kwh(unit)
    assert err.value.code == UNSUPPORTED_UNIT

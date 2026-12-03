"""Price adapters, in auto-detection priority order."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import tzinfo
from typing import Any

from ..models import PriceAdapter
from . import dynamic_energy_prices, generic_list
from .dynamic_energy_prices import DynamicEnergyPricesAdapter
from .generic_list import GenericListAdapter

# Specific formats first; generic_list last because it matches almost anything.
DEFAULT_ADAPTERS: tuple[PriceAdapter, ...] = (
    DynamicEnergyPricesAdapter(),
    GenericListAdapter(),
)


def build_adapter(config: Mapping[str, Any], naive_tz: tzinfo | None = None) -> PriceAdapter:
    """Rebuild an adapter from ``PriceAdapter.to_config()`` output."""
    name = config.get("adapter")
    if name == dynamic_energy_prices.NAME:
        return DynamicEnergyPricesAdapter()
    if name == generic_list.NAME:
        attributes = config.get("attributes")
        return GenericListAdapter(
            attributes=tuple(attributes) if attributes is not None else None,
            start_key=config.get("start_key"),
            end_key=config.get("end_key"),
            price_key=config.get("price_key"),
            slot_minutes=config.get("slot_minutes"),
            unit=config.get("unit"),
            naive_tz=naive_tz,
        )
    raise ValueError(f"unknown price adapter {name!r}")


__all__ = [
    "DEFAULT_ADAPTERS",
    "DynamicEnergyPricesAdapter",
    "GenericListAdapter",
    "build_adapter",
]

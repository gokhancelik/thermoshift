"""What goes into a diagnostics download (pure, no HA imports).

Users attach these files to public issues. The price sensor can be any sensor
(REST, template, vendor integration) with attributes such as account numbers,
addresses or tokens, so values are copied by **allow-list**: only what is
needed to debug price parsing.

* date/time values;
* numbers under price keys (the keys the adapters know or the user mapped,
  and any key containing "price"), and in price-like lists of plain numbers;
* everything else only as its type (``<int>``, ``<str>``);
* key and attribute names are kept if they look like identifiers.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .price_source import PriceAdapter, PriceSourceError, StateLike, read_slots
from .price_source.adapters.generic_list import END_KEYS, PRICE_KEYS, START_KEYS
from .price_source.errors import UNAVAILABLE_STATES
from .price_source.parsing import try_parse_datetime, try_parse_number

REDACTED = "**REDACTED**"
SAMPLE_ITEMS = 3
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")
_PRICE_LISTS = ("today", "tomorrow")  # lists of plain numbers


def _configured_names(adapter: PriceAdapter | None) -> frozenset[str]:
    """Attribute and key names the user approved in the config flow."""
    config = adapter.to_config() if adapter is not None else {}
    names = [config.get(k) for k in ("start_key", "end_key", "price_key")]
    names += config.get("attributes") or []
    return frozenset(n for n in names if isinstance(n, str))


def _name(key: Any, known: frozenset[str], index: int) -> str:
    text = str(key)
    return text if text in known or _IDENTIFIER.fullmatch(text) else f"<key {index}>"


def _value(value: Any, *, price: bool) -> Any:
    """``price``: this value sits where a price is expected."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and try_parse_datetime(value) is not None:
        return value
    if price and try_parse_number(value) is not None:
        return value
    if price and isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return f"<{type(value).__name__}>"


def _item(item: Any, price_keys: frozenset[str], known: frozenset[str], *, price_list: bool) -> Any:
    if not isinstance(item, Mapping):
        return _value(item, price=price_list)
    return {
        _name(k, known, i): _value(v, price=str(k) in price_keys or "price" in str(k).lower())
        for i, (k, v) in enumerate(item.items())
    }


def price_state_summary(
    state: StateLike | None, adapter: PriceAdapter | None = None
) -> dict[str, Any] | None:
    """The price sensor's shape, without its free-form content."""
    if state is None:
        return None
    configured = _configured_names(adapter)
    price_keys = frozenset(PRICE_KEYS) | {
        k for k in [(adapter.to_config() if adapter else {}).get("price_key")] if k
    }
    known = configured | frozenset(START_KEYS) | frozenset(END_KEYS) | frozenset(PRICE_KEYS)
    attributes: dict[str, Any] = {}
    for index, (key, value) in enumerate(state.attributes.items()):
        name = _name(key, known, index)
        if key == "unit_of_measurement":
            attributes[name] = value if isinstance(value, str) and len(value) <= 20 else _value(value, price=False)
        elif isinstance(value, (list, tuple)):
            lower = str(key).lower()
            price_list = str(key) in configured or lower in _PRICE_LISTS or "price" in lower
            attributes[name] = {
                "type": "list",
                "length": len(value),
                "sample": [
                    _item(v, price_keys, known, price_list=price_list) for v in value[:SAMPLE_ITEMS]
                ],
            }
        else:
            attributes[name] = {"type": type(value).__name__}
    text = state.state
    if text not in UNAVAILABLE_STATES and try_parse_number(text) is None:
        text = REDACTED
    return {"state": text, "attributes": attributes}


def price_reading(
    adapter: PriceAdapter | None, state: StateLike | None, now: datetime
) -> dict[str, Any]:
    """What the stored adapter reads from the sensor right now."""
    if adapter is None:
        return {"error": "not_configured"}
    try:
        slots = read_slots(adapter, state)
    except PriceSourceError as err:
        return {"error": err.code}  # the message may quote sensor content
    except Exception as err:  # noqa: BLE001 - diagnostics must always download
        return {"error": "unexpected", "type": type(err).__name__}
    prices: Sequence[float] = [slot.price for slot in slots]
    return {
        "slots": len(slots),
        "future_slots": sum(1 for slot in slots if slot.end > now),
        "first_start": slots[0].start.isoformat(),
        "last_end": slots[-1].end.isoformat(),
        "min_eur_kwh": min(prices),
        "max_eur_kwh": max(prices),
    }


def schedule_summary(weekly: Mapping[str, Any] | None) -> dict[str, list[list[str]]] | None:
    """Only the from/to times of the comfort schedule (blocks may carry custom data)."""
    if weekly is None:
        return None
    return {
        str(day): [[str(b.get("from")), str(b.get("to"))] for b in blocks if isinstance(b, Mapping)]
        for day, blocks in weekly.items()
        if isinstance(blocks, (list, tuple))
    }

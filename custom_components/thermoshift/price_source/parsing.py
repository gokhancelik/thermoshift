"""Parsing helpers shared by adapters."""

from __future__ import annotations

import math
from datetime import UTC, datetime, tzinfo
from typing import Any

from .errors import INVALID_PRICE_DATA, PriceSourceError


def try_parse_datetime(value: Any) -> datetime | None:
    """Parse an ISO string or datetime; return None if it is neither.

    Naive results are returned naive; ``to_utc`` decides what to do with them.
    """
    if isinstance(value, datetime):
        return value
    # Require a time part: a bare date ("2026-12-03") is not a slot start.
    if isinstance(value, str) and len(value) > 10 and value[10] in "T ":
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def to_utc(value: Any, naive_tz: tzinfo | None = None) -> datetime:
    """Parse ``value`` to an aware UTC datetime or raise."""
    parsed = try_parse_datetime(value)
    if parsed is None:
        raise PriceSourceError(INVALID_PRICE_DATA, f"not a date/time: {value!r}")
    if parsed.tzinfo is None:
        if naive_tz is None:
            raise PriceSourceError(
                INVALID_PRICE_DATA, f"date/time without time zone: {value!r}"
            )
        parsed = parsed.replace(tzinfo=naive_tz)
    return parsed.astimezone(UTC)


def try_parse_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:  # an absurdly large integer
            return None
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def to_price(value: Any) -> float:
    number = try_parse_number(value)
    if number is None:
        raise PriceSourceError(INVALID_PRICE_DATA, f"not a price: {value!r}")
    return number

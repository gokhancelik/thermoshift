"""Data types shared by all price adapters (no Home Assistant imports)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class PriceSlot:
    """One price interval.

    ``start`` / ``end`` are always aware UTC datetimes (converted on creation;
    naive values are rejected), so arithmetic is never wall-clock, which would
    be wrong across a DST switch. ``price`` is in EUR/kWh.
    """

    start: datetime
    end: datetime
    price: float

    def __post_init__(self) -> None:
        for name in ("start", "end"):
            value: datetime = getattr(self, name)
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"PriceSlot.{name} must be timezone-aware: {value!r}")
            if value.tzinfo is not UTC:
                object.__setattr__(self, name, value.astimezone(UTC))

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


class StateLike(Protocol):
    """The part of ``homeassistant.core.State`` the adapters read."""

    @property
    def entity_id(self) -> str: ...

    @property
    def state(self) -> str: ...

    @property
    def attributes(self) -> Mapping[str, Any]: ...


@dataclass(frozen=True, slots=True)
class RawState:
    """Plain ``StateLike`` for tests and for building states from JSON."""

    entity_id: str
    state: str
    attributes: Mapping[str, Any]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RawState:
        return cls(
            entity_id=data["entity_id"],
            state=str(data["state"]),
            attributes=dict(data.get("attributes", {})),
        )


class PriceAdapter(Protocol):
    """Reads one price-sensor format into ``PriceSlot``s."""

    name: str

    def matches(self, state: StateLike) -> bool:
        """Return True when this adapter recognises the state's format."""

    def read(self, state: StateLike) -> list[PriceSlot]:
        """Parse the state; raise ``PriceSourceError`` on bad data.

        Items whose price or start is missing (``None``) are skipped and
        become gaps; values that are present but malformed raise.
        """

    def resolve(self, state: StateLike) -> PriceAdapter:
        """Return an adapter with every auto-detected setting fixed.

        Stored after the config flow so runtime reads exactly what the user
        saw in the preview, instead of re-guessing on every update.
        """

    def to_config(self) -> dict[str, Any]:
        """Serialisable settings; ``build_adapter`` turns them back."""

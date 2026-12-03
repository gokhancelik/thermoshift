"""Planner data types (no Home Assistant imports).

A planner turns 15-minute price slots into a list of setpoint **offsets**
(°C relative to the zone's own scheduled target). Turning an offset into an
absolute setpoint is done by ``targets.compute_target``, which applies the
safety bounds; the planner never needs to know the thermostat's schedule.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from enum import StrEnum
from typing import Protocol

from ..price_source import PriceSlot


def _require_aware(name: str, value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware: {value!r}")


class StepReason(StrEnum):
    NORMAL = "normal"
    PEAK = "peak"  # set back during an expensive slot
    RECOVERY = "recovery"  # gradually restoring after a peak
    PREHEAT = "preheat"  # slightly warmer just before a peak


@dataclass(frozen=True, slots=True)
class PlanStep:
    start: datetime  # UTC
    end: datetime  # UTC
    price: float | None  # EUR/kWh; None for recovery steps beyond the price data
    offset: float  # °C relative to the scheduled target
    reason: StepReason


@dataclass(frozen=True, slots=True)
class Window:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        _require_aware("Window.start", self.start)
        _require_aware("Window.end", self.end)
        if self.end <= self.start:
            raise ValueError("Window must end after it starts")

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end


@dataclass(frozen=True, slots=True)
class DayDecision:
    """What was decided for one local day. Empty means "decided: nothing".

    ``complete`` is True only when the decision was made with prices for the
    whole day; otherwise it is not frozen until one of its windows starts.
    Defaults to False, the safe choice for decisions built elsewhere.
    """

    peaks: tuple[Window, ...] = ()
    preheats: tuple[Window, ...] = ()
    complete: bool = False


# local date -> decision. Feed it back via ``PlanRequest.previous`` so days
# that have begun keep their decision.
DayDecisions = Mapping[date, DayDecision]


@dataclass(frozen=True)
class Plan:
    steps: tuple[PlanStep, ...]
    days: DayDecisions = field(default_factory=dict)

    @property
    def peak_windows(self) -> tuple[Window, ...]:
        return tuple(w for day in sorted(self.days) for w in self.days[day].peaks)

    @property
    def preheat_windows(self) -> tuple[Window, ...]:
        return tuple(w for day in sorted(self.days) for w in self.days[day].preheats)

    def step_at(self, moment: datetime) -> PlanStep | None:
        return next((s for s in self.steps if s.start <= moment < s.end), None)

    def from_moment(self, moment: datetime) -> tuple[PlanStep, ...]:
        """Steps that are still current or in the future."""
        return tuple(s for s in self.steps if s.end > moment)

    def peak_active(self, moment: datetime) -> bool:
        return any(w.contains(moment) for w in self.peak_windows)


@dataclass(frozen=True)
class PlanRequest:
    """Everything a planner may use. Planners ignore what they don't need."""

    prices: Sequence[PriceSlot]  # 15-min UTC slots, may contain gaps
    tz: tzinfo  # local time zone, for calendar days
    now: datetime
    # Times when the schedule calls for comfort. None means "always comfort".
    comfort_windows: Sequence[Window] | None = None
    # ``days`` of the previous plan. A decision is kept once one of its
    # windows has started, or once its day has begun if it was made from the
    # complete day, so windows don't move when past prices drop out of the
    # sensor or new days are appended. The controller must persist it across
    # restarts, and drop it when the planner options change (a frozen
    # decision outranks new options).
    previous: DayDecisions | None = None

    def __post_init__(self) -> None:
        _require_aware("PlanRequest.now", self.now)


@dataclass(frozen=True)
class PeakSetbackOptions:
    setback_delta: float = 2.0  # °C, 0.5-4.0
    peak_hours_per_day: float = 2.0  # 1-6, a multiple of recovery_interval
    contiguous: bool = True
    only_during_comfort: bool = True
    preheat_before_peak: bool = False
    preheat_delta: float = 0.5  # °C, 0-2
    preheat_minutes: int = 60  # pre-heat may start this long before a peak
    # A window (or block) is set back only if its average price beats the
    # day's average by at least this much; pre-heat must be this much cheaper
    # than the window it precedes. Prevents setbacks on flat-price days.
    min_price_difference: float = 0.02  # EUR/kWh
    recovery_step: float = 0.5  # °C per recovery_interval
    # Every change (peak start/end, recovery steps, pre-heat) happens on a
    # boundary of this interval, so setpoint changes are never closer together.
    # 30 min protects heat-pump compressors from short-cycling.
    recovery_interval: timedelta = field(default=timedelta(minutes=30))

    def __post_init__(self) -> None:
        if not 0.5 <= self.setback_delta <= 4.0:
            raise ValueError("setback_delta must be between 0.5 and 4.0 °C")
        if not 1 <= self.peak_hours_per_day <= 6:
            raise ValueError("peak_hours_per_day must be between 1 and 6")
        if not 0 <= self.preheat_delta <= 2.0:
            raise ValueError("preheat_delta must be between 0 and 2.0 °C")
        if self.recovery_step <= 0 or self.min_price_difference < 0:
            raise ValueError("recovery_step must be > 0 and min_price_difference >= 0")
        interval = self.recovery_interval
        if interval not in _INTERVALS:
            # Must divide every local day (23/24/25 h) into whole blocks.
            raise ValueError("recovery_interval must be 15, 30 or 60 minutes")
        if timedelta(hours=self.peak_hours_per_day) % interval:
            raise ValueError("peak_hours_per_day must be a multiple of recovery_interval")
        if self.preheat_minutes < 0 or timedelta(minutes=self.preheat_minutes) % interval:
            raise ValueError("preheat_minutes must be a multiple of recovery_interval")


_INTERVALS = frozenset(timedelta(minutes=m) for m in (15, 30, 60))


class Planner(Protocol):
    name: str

    def plan(self, request: PlanRequest) -> Plan: ...

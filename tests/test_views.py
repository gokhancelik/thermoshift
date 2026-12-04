"""Entity values (pure) and zone pausing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.thermoshift.controller import (
    ThermostatView,
    ZoneController,
    ZoneDecision,
    ZoneMemory,
    ZoneStatus,
)
from custom_components.thermoshift.planner import Plan, PlanStep, StepReason, Window
from custom_components.thermoshift.views import (
    next_window,
    plan_attribute,
    strategy,
    windows_attribute,
    zone_attributes,
    zone_offset,
)

T0 = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
Q = timedelta(minutes=15)


def step(i: int, offset: float = 0.0, reason: StepReason = StepReason.NORMAL, price: float | None = 0.3) -> PlanStep:
    return PlanStep(T0 + i * Q, T0 + (i + 1) * Q, price, offset, reason)


def test_strategy() -> None:
    assert strategy(step(0), True) == "normal"
    assert strategy(step(0, -2, StepReason.PEAK), True) == "setback"
    assert strategy(step(0, -1, StepReason.RECOVERY), True) == "recovery"
    assert strategy(step(0, 0.5, StepReason.PREHEAT), True) == "preheat"
    assert strategy(None, True) == "fallback"
    assert strategy(step(0, -2, StepReason.PEAK), False) == "disabled"


def test_plan_attribute_merges_equal_steps_and_skips_the_past() -> None:
    plan = Plan(
        (
            step(0), step(1),  # past
            step(2, -2, StepReason.PEAK, 1.2), step(3, -2, StepReason.PEAK, 1.2),
            step(4, -2, StepReason.PEAK, 1.3),
            step(5, -1.5, StepReason.RECOVERY, None),
        )
    )
    items = plan_attribute(plan, T0 + 2 * Q + timedelta(minutes=1))
    assert [(i["start"], i["end"], i["offset"], i["reason"], i["price"]) for i in items] == [
        ((T0 + 2 * Q).isoformat(), (T0 + 4 * Q).isoformat(), -2, "setback", 1.2),
        ((T0 + 4 * Q).isoformat(), (T0 + 5 * Q).isoformat(), -2, "setback", 1.3),
        ((T0 + 5 * Q).isoformat(), (T0 + 6 * Q).isoformat(), -1.5, "recovery", None),
    ]
    assert plan_attribute(None, T0) == []


def test_plan_attribute_is_limited_to_24_hours() -> None:
    plan = Plan(tuple(step(i, price=0.1 * (i % 3)) for i in range(4 * 72)))
    items = plan_attribute(plan, T0)
    assert datetime.fromisoformat(items[-1]["start"]) < T0 + timedelta(hours=24)


def test_windows() -> None:
    windows = (Window(T0, T0 + 8 * Q), Window(T0 + 96 * Q, T0 + 104 * Q))
    assert windows_attribute(windows, T0 + 9 * Q) == [
        {"start": (T0 + 96 * Q).isoformat(), "end": (T0 + 104 * Q).isoformat()}
    ]
    assert next_window(windows, T0 + Q) == windows[0]
    assert next_window(windows, T0 + 200 * Q) is None


def test_zone_values() -> None:
    d = ZoneDecision(ZoneStatus.SETBACK, desired=19.0, baseline=21.0, offset=-2.0)
    assert zone_offset(d) == -2.0
    assert zone_offset(ZoneDecision(ZoneStatus.INACTIVE)) is None
    assert zone_offset(None) is None
    attrs = zone_attributes(d, None, T0)
    assert attrs["status"] == "setback" and attrs["baseline"] == 21.0 and attrs["paused_until"] is None


def test_pause_restores_and_expires() -> None:
    zone = ZoneController()
    view = ThermostatView(available=True, hvac_mode="heat", target=21.0)
    peak = step(0, -2, StepReason.PEAK)
    d = zone.evaluate(view, peak, T0)
    zone.record_write(d.write, T0, previous=21.0)
    zone.memory.paused_until = T0 + timedelta(hours=1)
    on_setback = ThermostatView(available=True, hvac_mode="heat", target=19.0)
    d = zone.evaluate(on_setback, peak, T0 + 5 * Q / 15)
    assert d.status is ZoneStatus.PAUSED and d.write == 21.0  # restored at once
    zone.record_write(21.0, T0 + 5 * Q / 15, previous=19.0)
    back = ThermostatView(available=True, hvac_mode="heat", target=21.0)
    assert zone.evaluate(back, peak, T0 + 2 * Q).status is ZoneStatus.PAUSED
    d = zone.evaluate(back, peak, T0 + 5 * Q)  # pause over (1 h 15 min later)
    assert d.status is ZoneStatus.SETBACK and d.write == 19.0
    assert zone.memory.paused_until is None
    assert ZoneMemory.from_dict(ZoneMemory(paused_until=T0).to_dict()).paused_until == T0

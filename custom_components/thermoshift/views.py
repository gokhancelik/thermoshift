"""Entity states and attributes from the runtime's data (pure, no HA imports)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .controller import ZoneDecision, ZoneStatus
from .planner import Plan, PlanStep, StepReason, Window

STRATEGY_NORMAL = "normal"
STRATEGY_SETBACK = "setback"
STRATEGY_RECOVERY = "recovery"
STRATEGY_PREHEAT = "preheat"
STRATEGY_FALLBACK = "fallback"
STRATEGY_DISABLED = "disabled"
STRATEGIES = [
    STRATEGY_NORMAL, STRATEGY_SETBACK, STRATEGY_RECOVERY, STRATEGY_PREHEAT,
    STRATEGY_FALLBACK, STRATEGY_DISABLED,
]
_FOR_REASON = {
    StepReason.NORMAL: STRATEGY_NORMAL,
    StepReason.PEAK: STRATEGY_SETBACK,
    StepReason.RECOVERY: STRATEGY_RECOVERY,
    StepReason.PREHEAT: STRATEGY_PREHEAT,
}
PLAN_HORIZON = timedelta(hours=24)  # keeps the attribute small (sent to every frontend)


def strategy(step: PlanStep | None, enabled: bool) -> str:
    """What the plan does now (all zones), for the strategy sensor."""
    if not enabled:
        return STRATEGY_DISABLED
    if step is None:
        return STRATEGY_FALLBACK  # no usable prices: zones follow their schedule
    return _FOR_REASON[step.reason]


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def plan_attribute(plan: Plan | None, now: datetime) -> list[dict[str, Any]]:
    """Current and upcoming steps (UTC ISO times), merged where unchanged."""
    if plan is None:
        return []
    items: list[dict[str, Any]] = []
    for step in plan.from_moment(now):
        if step.start >= now + PLAN_HORIZON:
            break
        item = {
            "start": _iso(step.start),
            "end": _iso(step.end),
            "price": step.price,
            "offset": step.offset,
            "reason": _FOR_REASON[step.reason],
        }
        last = items[-1] if items else None
        if (
            last is not None
            and last["end"] == item["start"]
            and (last["price"], last["offset"], last["reason"])
            == (item["price"], item["offset"], item["reason"])
        ):
            last["end"] = item["end"]
        else:
            items.append(item)
    return items


def windows_attribute(windows: tuple[Window, ...], now: datetime) -> list[dict[str, str]]:
    """Windows that haven't ended yet."""
    return [{"start": _iso(w.start), "end": _iso(w.end)} for w in windows if w.end > now]


def next_window(windows: tuple[Window, ...], now: datetime) -> Window | None:
    return next((w for w in windows if w.end > now), None)


def zone_offset(decision: ZoneDecision | None) -> float | None:
    """The zone's offset from its own setpoint right now (None if unknown)."""
    if decision is None or decision.status is ZoneStatus.INACTIVE:
        return None
    return round(decision.offset, 2)


def zone_attributes(
    decision: ZoneDecision | None,
    paused_until: datetime | None,
    now: datetime,
    observe_only: bool = False,
) -> dict[str, Any]:
    if decision is None:
        return {}
    if paused_until is not None and paused_until <= now:
        paused_until = None  # expired; cleared at the next cycle
    return {
        "status": decision.status.value,
        "desired": decision.desired,
        "baseline": decision.baseline,
        "waiting": decision.rate_limited,
        "paused_until": _iso(paused_until) if paused_until else None,
        # True: offset and desired are what it would set, not what it set.
        "observe_only": observe_only,
    }

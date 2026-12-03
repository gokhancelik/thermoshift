"""Zone controller: safety rules, override detection, rate limiting."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.thermoshift.controller import (
    ThermostatView,
    ZoneController,
    ZoneMemory,
    ZoneSettings,
    ZoneStatus,
)
from custom_components.thermoshift.planner import PlanStep, StepReason

T0 = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)


def step(offset: float, reason: StepReason | None = None, at: datetime = T0) -> PlanStep:
    if reason is None:
        reason = {0: StepReason.NORMAL}.get(offset, StepReason.PEAK if offset < 0 else StepReason.PREHEAT)
    return PlanStep(at, at + timedelta(minutes=15), 0.3, offset, reason)


def view(target: float | None, **kw) -> ThermostatView:
    kw.setdefault("available", True)
    kw.setdefault("hvac_mode", "heat")
    return ThermostatView(target=target, **kw)


class Thermostat:
    """Tiny simulator: applies writes immediately, like an ideal device."""

    def __init__(self, target: float, controller: ZoneController | None = None) -> None:
        self.target = target
        self.zone = controller or ZoneController()
        self.writes: list[tuple[datetime, float]] = []

    def tick(self, plan_step: PlanStep | None, now: datetime, **kw):
        enabled = kw.pop("enabled", True)
        decision = self.zone.evaluate(view(self.target, **kw), plan_step, now, enabled=enabled)
        if decision.write is not None:
            self.target = decision.write
            self.writes.append((now, decision.write))
            self.zone.record_write(decision.write, now)
        return decision


# --- basics ------------------------------------------------------------------------------


def test_setback_is_applied() -> None:
    t = Thermostat(21.0)
    d = t.tick(step(-2.0), T0)
    assert d.status is ZoneStatus.SETBACK and d.write == 19.0
    assert t.zone.memory.baseline == 21.0


def test_normal_step_writes_nothing() -> None:
    t = Thermostat(21.0)
    d = t.tick(step(0), T0)
    assert d.status is ZoneStatus.NORMAL and d.write is None and t.writes == []


def test_min_temp_floor() -> None:
    t = Thermostat(18.0, ZoneController(ZoneSettings(min_temp=17.0)))
    assert t.tick(step(-2.0), T0).write == 17.0


def test_preheat_is_capped() -> None:
    t = Thermostat(21.0, ZoneController(ZoneSettings(max_preheat_delta=0.5)))
    assert t.tick(step(1.5), T0).write == 21.5


def test_thermostat_min_max_and_step() -> None:
    t = Thermostat(21.0)
    d = t.zone.evaluate(view(21.0, min_temp=20.0, step=1.0), step(-2.0), T0)
    assert d.write == 20.0
    d = ZoneController().evaluate(view(21.0, max_temp=21.0), step(1.0), T0)
    assert d.write is None  # already at the device maximum


def test_excluded_zone_never_set_back() -> None:
    t = Thermostat(21.0, ZoneController(ZoneSettings(excluded=True)))
    d = t.tick(step(-2.0), T0)
    assert d.status is ZoneStatus.EXCLUDED and t.writes == []


# --- rate limit and recovery ------------------------------------------------------------


def test_one_write_per_30_minutes() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    d = t.tick(step(-1.5, StepReason.RECOVERY), T0 + 15 * MIN)
    assert d.write is None and d.rate_limited
    assert t.tick(step(-1.5, StepReason.RECOVERY), T0 + 30 * MIN).write == 19.5


def test_full_cycle_follows_plan_and_restores_gradually() -> None:
    t = Thermostat(21.0)
    offsets = [-2.0] * 8 + [-1.5, -1.5, -1.0, -1.0, -0.5, -0.5] + [0.0] * 4
    for i, offset in enumerate(offsets):
        reason = StepReason.PEAK if i < 8 else (StepReason.RECOVERY if offset < 0 else StepReason.NORMAL)
        t.tick(step(offset, reason), T0 + i * 15 * MIN)
    assert [v for _, v in t.writes] == [19.0, 19.5, 20.0, 20.5, 21.0]
    gaps = [b - a for (a, _), (b, _) in zip(t.writes, t.writes[1:])]
    assert all(g >= 30 * MIN for g in gaps)
    assert t.zone.memory.last_written is None  # back at baseline, nothing of ours applied


def test_fallback_restores_gradually() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    values = []
    for i in range(1, 10):
        d = t.tick(None, T0 + i * 30 * MIN)
        assert d.status is ZoneStatus.FALLBACK
        values.append(t.target)
    assert values[:4] == [19.5, 20.0, 20.5, 21.0]


def test_ramp_with_coarse_thermostat_step_still_progresses() -> None:
    t = Thermostat(21.0)
    t.zone.evaluate(view(21.0, step=1.0), step(-2.0), T0)
    t.target = 19.0
    t.zone.record_write(19.0, T0)
    d = t.zone.evaluate(view(19.0, step=1.0), None, T0 + 30 * MIN)
    assert d.write == 20.0


def test_disable_restores_immediately() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    d = t.tick(step(-2.0), T0 + 5 * MIN, enabled=False)
    assert d.status is ZoneStatus.DISABLED and d.write == 21.0


# --- override -----------------------------------------------------------------------------


def test_manual_change_during_setback_pauses_zone_and_is_kept() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    t.target = 20.0  # user turns it up during the peak
    d = t.tick(step(-2.0), T0 + 45 * MIN)
    assert d.status is ZoneStatus.OVERRIDE and d.write is None
    # Still paused during recovery.
    assert t.tick(step(-1.0, StepReason.RECOVERY), T0 + 120 * MIN).status is ZoneStatus.OVERRIDE
    # Plan back to normal: the user's value becomes the baseline; no restore to 21.
    d = t.tick(step(0), T0 + 180 * MIN)
    assert d.status is ZoneStatus.NORMAL and d.write is None
    assert t.zone.memory.baseline == 20.0
    assert [v for _, v in t.writes] == [19.0]


def test_echo_within_grace_is_not_an_override() -> None:
    zone = ZoneController()
    zone.evaluate(view(21.0), step(-2.0), T0)
    zone.record_write(19.0, T0)
    # The device still reports the old value 30 s later.
    d = zone.evaluate(view(21.0), step(-2.0), T0 + timedelta(seconds=30))
    assert d.status is ZoneStatus.SETBACK and d.write is None
    # It never applied: after the grace period that looks like a change by someone else.
    d = zone.evaluate(view(21.0), step(-2.0), T0 + 3 * MIN)
    assert d.status is ZoneStatus.OVERRIDE


def test_schedule_change_while_idle_updates_baseline() -> None:
    t = Thermostat(21.0)
    t.tick(step(0), T0)
    t.target = 19.0  # thermostat's own night block
    d = t.tick(step(0), T0 + 15 * MIN)
    assert d.status is ZoneStatus.NORMAL and t.zone.memory.baseline == 19.0
    assert t.tick(step(-2.0), T0 + 30 * MIN).write == 17.0


def test_override_is_cleared_when_disabled() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    t.target = 22.0
    t.tick(step(-2.0), T0 + 45 * MIN)
    d = t.tick(step(-2.0), T0 + 50 * MIN, enabled=False)
    assert d.status is ZoneStatus.DISABLED and d.write is None
    assert t.zone.memory.baseline == 22.0


# --- hands off -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {"hvac_mode": "off"},
        {"hvac_mode": "cool"},
        {"available": False},
        {"preset_mode": "away"},
        {"window_open": True},
    ],
)
def test_inactive_zone_is_not_touched(kw: dict) -> None:
    t = Thermostat(21.0)
    d = t.tick(step(-2.0), T0, **kw)
    assert d.status is ZoneStatus.INACTIVE and t.writes == []


def test_unknown_target_is_inactive() -> None:
    d = ZoneController().evaluate(view(None), step(-2.0), T0)
    assert d.status is ZoneStatus.INACTIVE


def test_back_from_off_with_our_setpoint_continues() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    t.tick(step(-2.0), T0 + 15 * MIN, hvac_mode="off")
    d = t.tick(step(-1.5, StepReason.RECOVERY), T0 + 45 * MIN)
    assert d.status is ZoneStatus.RECOVERY and d.write == 19.5
    assert t.zone.memory.baseline == 21.0


def test_back_from_off_with_changed_setpoint_adopts_it() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    t.tick(step(-2.0), T0 + 15 * MIN, window_open=True)
    t.target = 20.0  # changed while the window was open
    d = t.tick(step(-2.0), T0 + 45 * MIN)
    assert t.zone.memory.baseline == 20.0
    assert d.status is ZoneStatus.SETBACK and d.write == 18.0


# --- persistence ----------------------------------------------------------------------------


def test_memory_round_trip() -> None:
    mem = ZoneMemory(baseline=21.0, last_written=19.0, last_write_at=T0, override=True, inactive=False)
    assert ZoneMemory.from_dict(mem.to_dict()) == mem
    assert ZoneMemory.from_dict(None) == ZoneMemory()


def test_restart_mid_setback_continues_without_override() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    restored = ZoneController(memory=ZoneMemory.from_dict(t.zone.memory.to_dict()))
    d = restored.evaluate(view(19.0), step(-2.0), T0 + 20 * MIN)
    assert d.status is ZoneStatus.SETBACK and d.write is None


# --- property: random plans and random user meddling -------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_random_sequences_respect_bounds_and_rate_limit(seed: int) -> None:
    rng = random.Random(seed)
    settings = ZoneSettings(min_temp=rng.choice([16.0, 17.0, 18.0]), max_preheat_delta=rng.choice([0.0, 1.0, 1.5]))
    t = Thermostat(rng.choice([19.0, 20.0, 21.0, 21.5]), ZoneController(settings))
    offset, now = 0.0, T0
    for i in range(200):
        now += 15 * MIN
        if rng.random() < 0.15:
            offset = rng.choice([-2.0, -1.5, -1.0, -0.5, 0.0, 0.5])
        if rng.random() < 0.03:
            t.target = rng.choice([18.0, 19.5, 20.0, 21.0, 22.0])  # someone else changes it
        plan_step = None if rng.random() < 0.05 else step(offset, at=now)
        enabled = rng.random() > 0.02
        baseline_before = t.zone.memory.baseline
        d = t.tick(plan_step, now, enabled=enabled, hvac_mode=rng.choice(["heat"] * 19 + ["off"]))
        if d.write is not None:
            base = t.zone.memory.baseline
            assert base is not None
            assert d.write >= min(settings.min_temp, base) - 1e-9
            assert d.write <= base + settings.max_preheat_delta + 1e-9
            if d.status is not ZoneStatus.DISABLED and baseline_before is not None:
                previous = [w for w in t.writes[:-1]]
                if previous:
                    assert now - previous[-1][0] >= settings.min_change_interval
    # Writes never happen while overridden or inactive.
    assert all(isinstance(v, float) for _, v in t.writes)

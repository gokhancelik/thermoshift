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
    """Tiny device simulator.

    ``delay`` ticks pass before a write is reported; ``device_step`` rounds
    writes (to nearest) while the device doesn't report its step attribute.
    """

    def __init__(
        self, target: float, controller: ZoneController | None = None,
        *, delay: int = 0, device_step: float | None = None, failures: random.Random | None = None,
    ) -> None:
        self.failures = failures  # random failed writes (half of them still reach the device)
        self.target = target
        self.zone = controller or ZoneController()
        self.writes: list[tuple[datetime, float]] = []
        self.delay = delay
        self.device_step = device_step
        self._pending: list[list] = []  # [ticks_left, value]

    def _apply(self, value: float) -> float:
        if self.device_step:
            value = round(value / self.device_step) * self.device_step
        return value

    def tick(self, plan_step: PlanStep | None, now: datetime, **kw):
        enabled = kw.pop("enabled", True)
        for item in self._pending:
            item[0] -= 1
        while self._pending and self._pending[0][0] <= 0:
            self.target = self._pending.pop(0)[1]
        if self.device_step:
            kw.setdefault("step_reported", False)
        decision = self.zone.evaluate(view(self.target, **kw), plan_step, now, enabled=enabled)
        if decision.write is not None:
            if self.failures and self.failures.random() < 0.2:
                self.zone.record_failed_write(decision.write, now, previous=self.target)
                if self.failures.random() < 0.5:
                    self.target = self._apply(decision.write)  # applied anyway
                return decision
            self.writes.append((now, decision.write))
            self.zone.record_write(decision.write, now, previous=self.target)
            if self.delay:
                self._pending.append([self.delay, self._apply(decision.write)])
            else:
                self.target = self._apply(decision.write)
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
    t.zone.record_write(19.0, T0, previous=21.0)
    d = t.zone.evaluate(view(19.0, step=1.0), None, T0 + 30 * MIN)
    assert d.write == 20.0


def test_recovery_never_starts_a_setback() -> None:
    """A fresh start in the middle of a recovery leaves the zone alone."""
    t = Thermostat(21.0)
    d = t.tick(step(-0.5, StepReason.RECOVERY), T0)
    assert d.status is ZoneStatus.RECOVERY and d.write is None and t.writes == []
    assert t.tick(step(0), T0 + 30 * MIN).write is None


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


def test_pending_write_is_not_an_override_and_is_retried() -> None:
    zone = ZoneController()
    zone.evaluate(view(21.0), step(-2.0), T0)
    zone.record_write(19.0, T0, previous=21.0)
    # The device still reports the old value: waiting, not an override.
    for minutes in (1, 10, 20):
        d = zone.evaluate(view(21.0), step(-2.0), T0 + minutes * MIN)
        assert d.status is ZoneStatus.SETBACK and d.write is None
    # Retried after the rate limit.
    assert zone.evaluate(view(21.0), step(-2.0), T0 + 30 * MIN).write == 19.0


@pytest.mark.parametrize("delay", [1, 2, 3])
def test_late_echo_never_becomes_the_baseline(delay: int) -> None:
    """Review finding: a late echo turned the setback into the permanent baseline."""
    t = Thermostat(21.0, delay=delay)
    offsets = [-2.0] * 8 + [-1.5, -1.5, -1.0, -1.0, -0.5, -0.5] + [0.0] * 16
    for day in range(3):
        for i, offset in enumerate(offsets):
            reason = StepReason.PEAK if offset == -2 else (StepReason.RECOVERY if offset < 0 else StepReason.NORMAL)
            d = t.tick(step(offset, reason), T0 + timedelta(days=day) + i * 15 * MIN)
            assert d.status is not ZoneStatus.OVERRIDE
        assert t.zone.memory.baseline == 21.0
        assert t.target == 21.0


def test_device_rounding_is_learned_and_restore_completes() -> None:
    """Review finding: a device rounding 19.5 -> 19 became an override, then the baseline."""
    t = Thermostat(21.0, ZoneController(ZoneSettings(min_temp=16.0)), device_step=1.0)
    offsets = [-1.5] * 8 + [-1.0, -1.0, -0.5, -0.5] + [0.0] * 16
    for day in range(3):
        for i, offset in enumerate(offsets):
            reason = StepReason.PEAK if offset == -1.5 else (StepReason.RECOVERY if offset < 0 else StepReason.NORMAL)
            d = t.tick(step(offset, reason), T0 + timedelta(days=day) + i * 15 * MIN)
            assert d.status is not ZoneStatus.OVERRIDE
        assert t.zone.memory.baseline == 21.0 and t.target == 21.0


def test_late_echo_after_plan_returned_to_normal() -> None:
    t = Thermostat(21.0, delay=4)
    t.tick(step(-2.0), T0)
    for i in range(1, 10):
        t.tick(step(0), T0 + i * 15 * MIN)  # device applies 19 at tick 4, then we ramp back
    assert t.zone.memory.baseline == 21.0
    assert t.tick(step(0), T0 + 20 * 15 * MIN).status is ZoneStatus.NORMAL


def test_failed_write_that_reaches_the_device_is_still_ours() -> None:
    """Review finding: a timed-out write that applied anyway became the baseline."""
    zone = ZoneController()
    d = zone.evaluate(view(20.0), step(-2.0), T0)
    zone.record_failed_write(d.write, T0, previous=20.0)
    d = zone.evaluate(view(18.0), step(-2.0), T0 + MIN)
    assert d.status is ZoneStatus.SETBACK and d.write is None
    assert zone.memory.baseline == 20.0 and zone.memory.last_written == 18.0


def test_failed_write_is_retried_without_waiting_for_the_rate_limit() -> None:
    zone = ZoneController()
    zone.evaluate(view(20.0), step(-2.0), T0)
    zone.record_failed_write(18.0, T0, previous=20.0)
    assert zone.evaluate(view(20.0), step(-2.0), T0 + 5 * MIN).write == 18.0


def test_user_half_degree_change_is_not_rounding() -> None:
    """Review finding: a +0.5 by the user was taken for device rounding."""
    zone = ZoneController()
    zone.evaluate(view(20.0), step(-2.0), T0)
    zone.record_write(18.0, T0, previous=20.0)
    d = zone.evaluate(view(18.5), step(-2.0), T0 + 5 * MIN)
    assert d.status is ZoneStatus.OVERRIDE
    assert zone.memory.device_step is None


def test_rounding_onto_coarser_grid_is_learned() -> None:
    zone = ZoneController()
    zone.evaluate(view(21.0), step(-1.5), T0)
    zone.record_write(19.5, T0, previous=21.0)
    d = zone.evaluate(view(20.0, step_reported=False), step(-1.5), T0 + 5 * MIN)
    assert d.status is ZoneStatus.SETBACK and zone.memory.device_step == 1.0


def test_forced_restore_with_pending_write_sends_baseline() -> None:
    """Review finding: disabling while a write was pending left the queued setback."""
    zone = ZoneController()
    zone.evaluate(view(20.0), step(-2.0), T0)
    zone.record_write(18.0, T0, previous=20.0)
    d = zone.evaluate(view(20.0), step(-2.0), T0 + MIN, enabled=False)
    assert d.write == 20.0
    assert zone.restore_value(view(20.0, window_open=True)) == 20.0


def test_never_applied_write_expires() -> None:
    """Review finding: an ignored write kept the zone 'modifying' forever."""
    zone = ZoneController()
    zone.evaluate(view(20.0), step(-2.0), T0)
    zone.record_write(18.0, T0, previous=20.0)
    zone.evaluate(view(20.0), step(0), T0 + 30 * MIN)  # still pending: a late echo may come
    assert zone.modifying
    zone.evaluate(view(20.0), step(0), T0 + 61 * MIN)
    assert not zone.modifying
    # A later schedule change is just a new baseline, not an override.
    d = zone.evaluate(view(21.0), step(-2.0), T0 + 90 * MIN)
    assert d.status is ZoneStatus.SETBACK and zone.memory.baseline == 21.0


@pytest.mark.parametrize("inactive", [{"available": False}, {"window_open": True}])
def test_inactive_while_pending_keeps_the_baseline(inactive: dict) -> None:
    """Review finding: back from unavailable showing our older setback, it became the baseline."""
    zone = ZoneController()
    zone.evaluate(view(20.0), step(-3.0), T0)
    zone.record_write(17.0, T0, previous=20.0)
    zone.evaluate(view(17.0), step(-3.0), T0 + MIN)  # confirmed
    d = zone.evaluate(view(17.0), step(-2.5, StepReason.RECOVERY), T0 + 30 * MIN)
    zone.record_failed_write(d.write, T0 + 30 * MIN, previous=17.0)
    assert zone.evaluate(view(17.0, **inactive), step(-2.5, StepReason.RECOVERY), T0 + 35 * MIN).status is ZoneStatus.INACTIVE
    zone.evaluate(view(17.0), step(-2.5, StepReason.RECOVERY), T0 + 40 * MIN)
    assert zone.memory.baseline == 20.0
    for i in range(1, 12):
        zone.evaluate(view(zone.memory.last_written or 20.0), step(0), T0 + 40 * MIN + i * 30 * MIN)
        if zone.memory.write_from is not None:
            zone.memory.write_from = None  # device applies
    assert zone.memory.baseline == 20.0


def test_confirmed_failed_write_starts_the_rate_limit() -> None:
    zone = ZoneController()
    zone.evaluate(view(20.0), step(-2.0), T0)
    zone.record_failed_write(18.0, T0, previous=20.0)
    zone.evaluate(view(18.0), step(-2.0), T0 + 15 * MIN)  # it landed after all
    d = zone.evaluate(view(18.0), step(-1.5, StepReason.RECOVERY), T0 + 16 * MIN)
    assert d.write is None and d.rate_limited


def test_step_is_learned_only_when_the_device_does_not_report_one() -> None:
    zone = ZoneController()
    zone.evaluate(view(21.0), step(-1.5), T0)
    zone.record_write(19.5, T0, previous=21.0)
    zone.evaluate(view(20.0), step(-1.5), T0 + 5 * MIN)  # reported step 0.5: the user's click
    assert zone.memory.device_step is None and zone.memory.override


def test_rate_limit_tolerates_timer_jitter() -> None:
    """Review finding: a tick a few ms early slipped a whole 15-minute block."""
    t = Thermostat(21.0)
    t.tick(step(0.5, StepReason.PREHEAT), T0 + timedelta(seconds=5, milliseconds=120))
    d = t.tick(step(-2.0), T0 + 30 * MIN + timedelta(seconds=5, milliseconds=40))
    assert d.write == 19.0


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


def test_auto_mode_is_hands_off() -> None:
    """``auto`` follows the device's own schedule; writing would break it."""
    assert ZoneController().evaluate(view(21.0, hvac_mode="auto"), step(-2.0), T0).status is ZoneStatus.INACTIVE


def test_restore_value_for_inactive_zone() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    zone = t.zone
    assert zone.restore_value(view(19.0, window_open=True)) == 21.0
    assert zone.restore_value(view(19.0, preset_mode="away")) is None  # may cancel the preset
    assert zone.restore_value(view(19.0, hvac_mode="off")) is None  # never switch it on
    assert zone.restore_value(view(19.0, available=False)) is None
    assert zone.restore_value(view(20.0, window_open=True)) is None  # not our value any more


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
    mem = ZoneMemory(baseline=21.0, last_written=19.0, last_write_at=T0, override=True,
                     inactive=False, write_from=21.0, device_step=1.0, pending_since=T0)
    assert ZoneMemory.from_dict(mem.to_dict()) == mem
    assert ZoneMemory.from_dict(None) == ZoneMemory()


def test_restart_mid_setback_continues_without_override() -> None:
    t = Thermostat(21.0)
    t.tick(step(-2.0), T0)
    restored = ZoneController(memory=ZoneMemory.from_dict(t.zone.memory.to_dict()))
    d = restored.evaluate(view(19.0), step(-2.0), T0 + 20 * MIN)
    assert d.status is ZoneStatus.SETBACK and d.write is None


# --- property: random plans, devices and user meddling ------------------------------------------


@pytest.mark.parametrize("seed", range(60))
def test_random_sequences_respect_bounds_and_rate_limit(seed: int) -> None:
    rng = random.Random(seed)
    settings = ZoneSettings(min_temp=rng.choice([16.0, 17.0, 18.0]), max_preheat_delta=rng.choice([0.0, 1.0, 1.5]))
    initial = rng.choice([19.0, 20.0, 21.0, 21.5])
    t = Thermostat(
        initial, ZoneController(settings),
        delay=rng.choice([0, 0, 1, 2]), device_step=rng.choice([None, None, 1.0]),
        failures=random.Random(seed + 1) if rng.random() < 0.3 else None,
    )
    offset, now = 0.0, T0
    meddled = False
    for _ in range(300):
        now += 15 * MIN + timedelta(milliseconds=rng.randint(-200, 200))
        if rng.random() < 0.15:
            offset = rng.choice([-2.0, -1.5, -1.0, -0.5, 0.0, 0.5])
        if rng.random() < 0.03:
            t.target = rng.choice([18.0, 19.5, 20.0, 21.0, 22.0])  # someone else changes it
            meddled = True
        plan_step = None if rng.random() < 0.05 else step(offset, at=now)
        enabled = rng.random() > 0.02
        mode = rng.choice(["heat"] * 17 + ["off"])
        extra = rng.choice([{}] * 16 + [{"available": False}, {"window_open": True}])
        d = t.tick(plan_step, now, enabled=enabled, hvac_mode=mode, **extra)
        if extra:
            assert d.write is None
            continue
        if d.write is None:
            continue
        base = t.zone.memory.baseline
        assert base is not None
        assert mode == "heat"  # never writes to an inactive zone
        assert d.status is not ZoneStatus.OVERRIDE
        assert d.write >= min(settings.min_temp, base) - 1e-9
        assert d.write <= base + settings.max_preheat_delta + 1e-9
        if d.status is not ZoneStatus.DISABLED and len(t.writes) > 1:
            assert now - t.writes[-2][0] >= settings.min_change_interval - timedelta(minutes=2)
    if not meddled:
        # Without anyone else touching it, the baseline never drifts.
        assert t.zone.memory.baseline == initial


def test_preview_shows_the_plan_without_changing_anything() -> None:
    zone = ZoneController()
    zone.evaluate(view(21.0), step(-2.0), T0, enabled=False)
    before = zone.memory.to_dict()
    decision = zone.preview(view(21.0), step(-2.0), T0)
    assert (decision.status, decision.desired, decision.offset) == (ZoneStatus.SETBACK, 19.0, -2.0)
    assert decision.write is None
    assert zone.preview(view(21.0), None, T0).status is ZoneStatus.FALLBACK
    assert zone.preview(view(21.0, window_open=True), step(-2.0), T0).status is ZoneStatus.INACTIVE
    assert zone.memory.to_dict() == before
    zone.memory.paused_until = T0 + MIN
    assert zone.preview(view(21.0), step(-2.0), T0).status is ZoneStatus.PAUSED
    zone.memory.paused_until = None
    zone.settings = ZoneSettings(excluded=True)
    assert zone.preview(view(21.0), step(-2.0), T0).desired == 21.0


@pytest.mark.parametrize("seed", range(200))
def test_observing_only_ever_writes_the_baseline(seed: int) -> None:
    """Observe-only evaluates zones as disabled: whatever happened before and
    whatever others do to the thermostat, a write only gives it its own value."""
    rng = random.Random(seed)
    device = Thermostat(
        21.0, delay=rng.choice([0, 0, 2, 5]),
        failures=random.Random(seed + 1) if rng.random() < 0.5 else None,
    )
    control_ticks = rng.choice([0, 1, 3, 10])  # 0: observing from the first cycle
    now = T0
    for _ in range(control_ticks):
        device.tick(step(-2.0), now)
        now += 15 * MIN
    for _ in range(60):
        if rng.random() < 0.2:
            device.target = rng.choice([17.0, 19.0, 20.0, 21.0, 22.0])
        decision = device.tick(step(-2.0), now, enabled=False)
        if decision.write is not None:
            assert control_ticks, "never controlled: nothing to take back"
            assert decision.write == decision.baseline == device.zone.memory.baseline
        now += 15 * MIN


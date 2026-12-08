"""Per-zone controller: decides whether to write a setpoint (no HA imports).

The runtime feeds it what the thermostat currently shows (``ThermostatView``)
and the plan step for "now"; it answers with a ``ZoneDecision``: maybe a
setpoint to write, and a status for the entities. After a successful write
the runtime calls ``record_write``.

Rules (all tested):

* **Baseline.** The zone's own scheduled setpoint is whatever the thermostat
  shows while Thermoshift is not modifying it. Changes made while we are not
  modifying it (a schedule block, the user) simply update the baseline.
* **Manual override wins.** If the setpoint changes while a setback/pre-heat
  of ours is applied, and it wasn't our write, the zone pauses. The user's
  setpoint is kept; when the plan returns to normal it becomes the baseline.
* **Write confirmation.** Devices report a write late (cloud polling, sleepy
  TRVs) and may round or clamp it. A write stays *pending* while the device
  still shows the value it had before (however long that takes; it is retried
  after the rate limit). A failed or timed-out write is pending too (cloud
  devices often apply it anyway). The first different value is the device's
  version of our write only if it is our value rounded onto a coarser grid
  (0.5 or 1 °C, which teaches us the device's step) or clamped to the
  device's min/max; anything else is someone else's change. A pending write
  the plan no longer wants is dropped after ``PENDING_EXPIRY`` (not sooner: a
  late echo after the plan returned to normal must still count as ours). (A user who sets the old value back
  before a late echo arrives is indistinguishable from "not applied yet". A
  device that reports a finer step than it really uses looks like a user
  changing our write, so the zone pauses until the event ends.) So a late or rounded
  echo is never mistaken for an override, and a setback can never become the
  baseline.
* **Rate limit.** At most one write per ``min_change_interval`` (default 30
  min minus ``RATE_TOLERANCE`` = 28 min, which absorbs timer jitter around
  block boundaries; compressor protection) —
  except when Thermoshift is disabled, which restores the baseline
  immediately.
* **Gradual restore.** While below the baseline, the setpoint rises by at most
  ``ramp_step`` per write, also in fallback (stale prices). Recovery only ever
  raises: a recovery step never starts a setback (e.g. after a restart or
  install in the middle of a recovery whose setback we never applied).
* **Hands off** when the zone is unavailable, not in ``heat`` mode (``off``,
  ``auto`` follows the device's own schedule, ``heat_cool`` may be cooling),
  in an away preset, or its window is open. ``restore_value`` still puts our
  setpoint back on a heating zone with an open window when the integration is
  removed (not on presets: writing may cancel them).
* **Pause.** ``memory.paused_until`` (service ``pause_zone``) treats the zone
  as disabled until then: back to its baseline at once, no setbacks.
* **Bounds** from ``compute_target`` (``min_temp`` floor, max pre-heat) and
  the thermostat's own min/max and step.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from ..planner import PlanStep, StepReason, compute_target, round_to_step

ACTIVE_HVAC_MODES = frozenset({"heat"})
INACTIVE_PRESETS = frozenset({"away", "vacation", "holiday", "frost_protection"})
_TOL = 0.01
PENDING_EXPIRY = timedelta(hours=1)
DEVICE_GRIDS = (0.5, 1.0)  # setpoint steps a device may round our writes onto
RATE_TOLERANCE = timedelta(minutes=2)  # timer jitter around block boundaries


class ZoneStatus(StrEnum):
    NORMAL = "normal"
    SETBACK = "setback"
    RECOVERY = "recovery"
    PREHEAT = "preheat"
    OVERRIDE = "override"  # paused: the user changed the setpoint
    INACTIVE = "inactive"  # off / unavailable / away / window open
    FALLBACK = "fallback"  # no valid plan (prices missing or stale)
    DISABLED = "disabled"  # master switch off
    PAUSED = "paused"  # paused by the pause_zone service
    EXCLUDED = "excluded"  # zone opted out of setbacks


_STATUS_FOR_REASON = {
    StepReason.NORMAL: ZoneStatus.NORMAL,
    StepReason.PEAK: ZoneStatus.SETBACK,
    StepReason.RECOVERY: ZoneStatus.RECOVERY,
    StepReason.PREHEAT: ZoneStatus.PREHEAT,
}


@dataclass(frozen=True)
class ThermostatView:
    """What the climate entity currently shows."""

    available: bool
    hvac_mode: str | None
    target: float | None
    min_temp: float | None = None
    max_temp: float | None = None
    step: float = 0.5
    step_reported: bool = True  # False: the device has no step attribute (0.5 assumed)
    preset_mode: str | None = None
    window_open: bool = False

    @property
    def active(self) -> bool:
        return (
            self.available
            and self.target is not None
            and self.hvac_mode in ACTIVE_HVAC_MODES
            and (self.preset_mode or "").lower() not in INACTIVE_PRESETS
            and not self.window_open
        )


@dataclass(frozen=True)
class ZoneSettings:
    min_temp: float = 17.0  # setback floor
    max_preheat_delta: float = 1.5  # max °C above the scheduled target
    excluded: bool = False  # opt out of setbacks (e.g. bathroom, nursery)
    min_change_interval: timedelta = timedelta(minutes=30)
    ramp_step: float = 0.5  # max rise per write while restoring


@dataclass
class ZoneMemory:
    """Persisted per-zone state."""

    baseline: float | None = None
    last_written: float | None = None
    last_write_at: datetime | None = None
    override: bool = False
    inactive: bool = False
    # What the device showed when we wrote; None once the write is confirmed.
    write_from: float | None = None
    pending_since: datetime | None = None
    paused_until: datetime | None = None
    # Step learned from a device rounding our writes (when it doesn't report one).
    device_step: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline,
            "last_written": self.last_written,
            "last_write_at": self.last_write_at.isoformat() if self.last_write_at else None,
            "override": self.override,
            "inactive": self.inactive,
            "write_from": self.write_from,
            "device_step": self.device_step,
            "pending_since": self.pending_since.isoformat() if self.pending_since else None,
            "paused_until": self.paused_until.isoformat() if self.paused_until else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ZoneMemory:
        if not data:
            return cls()
        at = data.get("last_write_at")
        since = data.get("pending_since")
        paused = data.get("paused_until")
        return cls(
            baseline=data.get("baseline"),
            last_written=data.get("last_written"),
            last_write_at=datetime.fromisoformat(at) if at else None,
            override=bool(data.get("override", False)),
            inactive=bool(data.get("inactive", False)),
            write_from=data.get("write_from"),
            device_step=data.get("device_step"),
            pending_since=datetime.fromisoformat(since) if since else None,
            paused_until=datetime.fromisoformat(paused) if paused else None,
        )


@dataclass(frozen=True)
class ZoneDecision:
    status: ZoneStatus
    write: float | None = None  # setpoint to send now, if any
    desired: float | None = None  # what the zone should be at
    baseline: float | None = None
    offset: float = 0.0  # desired - baseline
    rate_limited: bool = False


def _same(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) < _TOL


def _on_grid(value: float, grid: float) -> bool:
    return abs(value / grid - round(value / grid)) * grid < _TOL


@dataclass
class ZoneController:
    settings: ZoneSettings = field(default_factory=ZoneSettings)
    memory: ZoneMemory = field(default_factory=ZoneMemory)

    @property
    def modifying(self) -> bool:
        """True while a setpoint of ours differs from the baseline."""
        mem = self.memory
        return mem.last_written is not None and not _same(mem.last_written, mem.baseline)

    def record_write(self, value: float, now: datetime, previous: float | None = None) -> None:
        """Call after a successful write; ``previous`` is what the device showed."""
        self.memory.last_written = value
        self.memory.last_write_at = now
        self.memory.write_from = previous
        self.memory.pending_since = now

    def record_failed_write(self, value: float, now: datetime, previous: float | None) -> None:
        """Call after a failed/timed-out write: the device may still apply it.

        The write is pending like a successful one, but doesn't start the rate
        limit (the caller gates retries)."""
        self.memory.last_written = value
        self.memory.write_from = previous
        self.memory.pending_since = now

    def restore_value(self, view: ThermostatView) -> float | None:
        """Baseline to write when Thermoshift is removed or disabled.

        Also for inactive zones (window open, away) that still show our value;
        never for zones that are off or unavailable, to avoid switching them on.
        """
        mem = self.memory
        if (
            view.available
            and view.hvac_mode in ACTIVE_HVAC_MODES
            and (view.preset_mode or "").lower() not in INACTIVE_PRESETS
            and self.modifying
            and (_same(view.target, mem.last_written) or _same(view.target, mem.write_from))
        ):
            return mem.baseline
        return None

    def _rate_limited(self, now: datetime) -> bool:
        last = self.memory.last_write_at
        return last is not None and now - last < self.settings.min_change_interval - RATE_TOLERANCE

    def _confirm_write(self, view: ThermostatView, target: float) -> bool:
        """Settle a pending write. Returns True while still waiting for the device."""
        mem = self.memory
        if mem.write_from is None or mem.last_written is None:
            return False
        if _same(target, mem.last_written):
            self._confirmed()  # applied exactly
            return False
        if _same(target, mem.write_from):
            return True  # not reported yet (or not applied: retried after the rate limit)
        written = mem.last_written
        for grid in DEVICE_GRIDS:
            if (
                not view.step_reported
                and not _on_grid(written, grid)
                and _on_grid(target, grid)
                and abs(target - written) <= grid / 2 + _TOL
            ):
                # The device rounded our write onto its coarser grid.
                mem.last_written = target
                mem.device_step = max(mem.device_step or 0.0, grid)
                self._confirmed()
                return False
        if _same(target, view.min_temp) or _same(target, view.max_temp):
            mem.last_written = target  # clamped to the device's range
            self._confirmed()
            return False
        mem.write_from = None  # someone else's change
        return False

    def _confirmed(self) -> None:
        """The pending write applied: it counts for the rate limit from when it was sent."""
        mem = self.memory
        mem.write_from = None
        if mem.pending_since is not None and (mem.last_write_at is None or mem.pending_since > mem.last_write_at):
            mem.last_write_at = mem.pending_since

    def _step(self, view: ThermostatView) -> float:
        return max(view.step, self.memory.device_step or 0.0)

    def paused(self, now: datetime) -> bool:
        until = self.memory.paused_until
        return until is not None and now < until

    def preview(self, view: ThermostatView, step: PlanStep | None, now: datetime) -> ZoneDecision:
        """What the zone would be set to if it were controlled. Changes nothing.

        For observe-only mode, after ``evaluate(..., enabled=False)`` has
        updated the baseline. No rate limit or ramp: it shows the plan.
        """
        baseline = self.memory.baseline
        if not view.active or baseline is None:
            return ZoneDecision(ZoneStatus.INACTIVE, baseline=baseline)
        desired = baseline
        if self.paused(now):
            status = ZoneStatus.PAUSED
        elif step is None:
            status = ZoneStatus.FALLBACK
        elif self.settings.excluded:
            status = ZoneStatus.EXCLUDED
        else:
            desired = compute_target(
                baseline,
                step.offset,
                min_temp=self.settings.min_temp,
                max_above_scheduled=self.settings.max_preheat_delta,
                step=self._step(view),
            )
            status = _STATUS_FOR_REASON[step.reason]
        desired = self._clamp(desired, view, baseline)
        return ZoneDecision(status, desired=desired, baseline=baseline, offset=desired - baseline)

    def evaluate(
        self,
        view: ThermostatView,
        step: PlanStep | None,
        now: datetime,
        *,
        enabled: bool = True,
    ) -> ZoneDecision:
        if self.memory.paused_until is not None and not self.paused(now):
            self.memory.paused_until = None  # pause is over
        if not enabled or not self.paused(now):
            return self._evaluate(view, step, now, enabled=enabled)
        decision = self._evaluate(view, step, now, enabled=False)
        if decision.status is ZoneStatus.DISABLED:
            decision = replace(decision, status=ZoneStatus.PAUSED)
        return decision

    def _evaluate(
        self,
        view: ThermostatView,
        step: PlanStep | None,
        now: datetime,
        *,
        enabled: bool,
    ) -> ZoneDecision:
        mem = self.memory
        if not view.active:
            mem.inactive = True
            return ZoneDecision(ZoneStatus.INACTIVE, baseline=mem.baseline)
        target = view.target
        assert target is not None

        if mem.inactive:
            # Back from off/away/window: keep tracking only if nothing changed.
            mem.inactive = False
            ours = _same(target, mem.last_written) or (
                mem.write_from is not None and _same(target, mem.write_from)
            )
            if not ours:
                self._adopt(target)

        if mem.baseline is None:
            self._adopt(target)

        pending = self._confirm_write(view, target)
        expected = mem.last_written if mem.last_written is not None else mem.baseline
        if not pending and not _same(target, expected):
            if self.modifying:
                mem.override = True  # someone else changed our setback/pre-heat
            else:
                self._adopt(target)  # schedule or user changed it while idle

        if mem.override:
            if not enabled or step is None or step.offset == 0:
                # The event is over (or we stop): the user's value is the new baseline.
                mem.override = False
                self._adopt(target)
            else:
                return ZoneDecision(
                    ZoneStatus.OVERRIDE, desired=target, baseline=mem.baseline,
                    offset=target - (mem.baseline or target),
                )

        baseline = mem.baseline
        assert baseline is not None
        force = False
        if not enabled:
            desired, status, force = baseline, ZoneStatus.DISABLED, True
        elif step is None:
            desired, status = baseline, ZoneStatus.FALLBACK
        elif self.settings.excluded:
            desired, status = baseline, ZoneStatus.EXCLUDED
        else:
            desired = compute_target(
                baseline,
                step.offset,
                min_temp=self.settings.min_temp,
                max_above_scheduled=self.settings.max_preheat_delta,
                step=self._step(view),
            )
            status = _STATUS_FOR_REASON[step.reason]

        desired = self._clamp(desired, view, baseline)
        if status is ZoneStatus.RECOVERY and desired < target:
            desired = min(target, baseline)
        if not force and desired > target + _TOL and target < baseline - _TOL:
            # Restoring: never jump back up (backup heater / compressor boost).
            device_step = self._step(view)
            ramp = max(self.settings.ramp_step, device_step)
            desired = min(desired, round_to_step(target + ramp, device_step, toward=target))

        decision = ZoneDecision(status, desired=desired, baseline=baseline, offset=desired - baseline)
        if _same(desired, target) and not (force and pending):
            since = mem.pending_since
            if pending and (since is None or now - since >= PENDING_EXPIRY):
                # Never applied, and the old value is what we want again:
                # drop the write we no longer want.
                mem.write_from = None
                mem.last_written = target
                pending = False
            if _same(desired, baseline) and not pending:
                mem.last_written = None  # back at the baseline: nothing of ours applied
            return decision
        # (When forced with a write pending, send the baseline anyway: it
        # replaces the value a sleepy device may still have queued.)
        if not force and self._rate_limited(now):
            return ZoneDecision(status, desired=desired, baseline=baseline,
                                offset=desired - baseline, rate_limited=True)
        return ZoneDecision(status, write=desired, desired=desired, baseline=baseline,
                            offset=desired - baseline)

    def _adopt(self, target: float) -> None:
        self.memory.baseline = target
        self.memory.last_written = None
        self.memory.write_from = None

    @staticmethod
    def _clamp(value: float, view: ThermostatView, baseline: float) -> float:
        if view.min_temp is not None:
            value = max(value, min(view.min_temp, baseline))
        if view.max_temp is not None:
            value = min(value, max(view.max_temp, baseline))
        return value

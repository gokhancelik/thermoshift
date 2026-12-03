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
* **Echo grace.** Right after a write, state updates may still show the old
  value; mismatches within ``write_grace`` are ignored.
* **Rate limit.** At most one write per ``min_change_interval`` (default 30
  min, compressor protection) — except when Thermoshift is disabled, which
  restores the baseline immediately.
* **Gradual restore.** While below the baseline, the setpoint rises by at most
  ``ramp_step`` per write, also in fallback (stale prices).
* **Hands off** when the zone is unavailable, not heating (``off``, cooling),
  in an away preset, or its window is open.
* **Bounds** from ``compute_target`` (``min_temp`` floor, max pre-heat) and
  the thermostat's own min/max and step.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from ..planner import PlanStep, StepReason, compute_target, round_to_step

ACTIVE_HVAC_MODES = frozenset({"heat", "heat_cool", "auto"})
INACTIVE_PRESETS = frozenset({"away", "vacation", "holiday", "frost_protection"})
_TOL = 0.01


class ZoneStatus(StrEnum):
    NORMAL = "normal"
    SETBACK = "setback"
    RECOVERY = "recovery"
    PREHEAT = "preheat"
    OVERRIDE = "override"  # paused: the user changed the setpoint
    INACTIVE = "inactive"  # off / unavailable / away / window open
    FALLBACK = "fallback"  # no valid plan (prices missing or stale)
    DISABLED = "disabled"  # master switch off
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
    write_grace: timedelta = timedelta(minutes=2)
    ramp_step: float = 0.5  # max rise per write while restoring


@dataclass
class ZoneMemory:
    """Persisted per-zone state."""

    baseline: float | None = None
    last_written: float | None = None
    last_write_at: datetime | None = None
    override: bool = False
    inactive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline,
            "last_written": self.last_written,
            "last_write_at": self.last_write_at.isoformat() if self.last_write_at else None,
            "override": self.override,
            "inactive": self.inactive,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ZoneMemory:
        if not data:
            return cls()
        at = data.get("last_write_at")
        return cls(
            baseline=data.get("baseline"),
            last_written=data.get("last_written"),
            last_write_at=datetime.fromisoformat(at) if at else None,
            override=bool(data.get("override", False)),
            inactive=bool(data.get("inactive", False)),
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


@dataclass
class ZoneController:
    settings: ZoneSettings = field(default_factory=ZoneSettings)
    memory: ZoneMemory = field(default_factory=ZoneMemory)

    @property
    def modifying(self) -> bool:
        """True while a setpoint of ours differs from the baseline."""
        mem = self.memory
        return mem.last_written is not None and not _same(mem.last_written, mem.baseline)

    def record_write(self, value: float, now: datetime) -> None:
        self.memory.last_written = value
        self.memory.last_write_at = now

    def evaluate(
        self,
        view: ThermostatView,
        step: PlanStep | None,
        now: datetime,
        *,
        enabled: bool = True,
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
            if not _same(target, mem.last_written):
                self._adopt(target)

        if mem.baseline is None:
            self._adopt(target)

        in_grace = mem.last_write_at is not None and now - mem.last_write_at < self.settings.write_grace
        expected = mem.last_written if mem.last_written is not None else mem.baseline
        if not in_grace and not _same(target, expected):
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
                step=view.step,
            )
            status = _STATUS_FOR_REASON[step.reason]

        desired = self._clamp(desired, view, baseline)
        if not force and desired > target + _TOL and target < baseline - _TOL:
            # Restoring: never jump back up (backup heater / compressor boost).
            ramp = max(self.settings.ramp_step, view.step)
            desired = min(desired, round_to_step(target + ramp, view.step, toward=target))

        decision = ZoneDecision(status, desired=desired, baseline=baseline, offset=desired - baseline)
        if _same(desired, target):
            if _same(desired, baseline):
                mem.last_written = None  # back at the baseline: nothing of ours applied
            return decision
        if in_grace and not force:
            return ZoneDecision(status, desired=desired, baseline=baseline,
                                offset=desired - baseline, rate_limited=True)
        if (
            not force
            and mem.last_write_at is not None
            and now - mem.last_write_at < self.settings.min_change_interval
        ):
            return ZoneDecision(status, desired=desired, baseline=baseline,
                                offset=desired - baseline, rate_limited=True)
        return ZoneDecision(status, write=desired, desired=desired, baseline=baseline,
                            offset=desired - baseline)

    def _adopt(self, target: float) -> None:
        self.memory.baseline = target
        self.memory.last_written = None

    @staticmethod
    def _clamp(value: float, view: ThermostatView, baseline: float) -> float:
        if view.min_temp is not None:
            value = max(value, min(view.min_temp, baseline))
        if view.max_temp is not None:
            value = min(value, max(view.max_temp, baseline))
        return value

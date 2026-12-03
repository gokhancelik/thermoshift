"""Turn a plan offset into a safe absolute setpoint (safety rules live here)."""

from __future__ import annotations

import math


def round_to_step(value: float, step: float, *, toward: float) -> float:
    """Round ``value`` to the thermostat's step, toward ``toward``, never past it.

    Rounding toward the scheduled target means a setback is never deeper and
    a pre-heat never higher than planned. If the scheduled target itself is
    off the step grid, the result stops at the scheduled target rather than
    crossing it.
    """
    if step <= 0 or value == toward:
        return value
    units = value / step
    if value > toward:
        return max(round(math.floor(units + 1e-9) * step, 4), toward)
    return min(round(math.ceil(units - 1e-9) * step, 4), toward)


def compute_target(
    scheduled: float,
    offset: float,
    *,
    min_temp: float,
    max_above_scheduled: float,
    step: float = 0.5,
) -> float:
    """Setpoint for a zone whose own schedule asks for ``scheduled``.

    * Offset 0 returns ``scheduled`` unchanged: Thermoshift doesn't touch it.
    * A setback never goes below ``min_temp``. If the schedule itself is
      already lower (e.g. a night setback), a setback keeps the scheduled
      value: never colder than the schedule, and not raised to ``min_temp``.
    * Never more than ``max_above_scheduled`` above the scheduled target.
    * Rounding goes toward the schedule, so a setback or pre-heat smaller
      than the thermostat's step disappears (e.g. -0.5 °C with a 1 °C step).
    """
    if offset == 0:
        return scheduled
    if offset < 0:
        target = max(scheduled + offset, min(min_temp, scheduled))
    else:
        target = min(scheduled + offset, scheduled + max(0.0, max_above_scheduled))
    target = round_to_step(target, step, toward=scheduled)
    if offset < 0:
        # Rounding up toward the schedule can't break the floor; stay explicit.
        target = max(target, min(min_temp, scheduled))
    return target

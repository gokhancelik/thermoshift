"""Offset -> absolute setpoint, with the safety bounds."""

from __future__ import annotations

import pytest

from custom_components.thermoshift.planner import compute_target, round_to_step


def _t(scheduled: float, offset: float, **kw) -> float:
    kw.setdefault("min_temp", 17.0)
    kw.setdefault("max_above_scheduled", 1.5)
    return compute_target(scheduled, offset, **kw)


def test_plain_setback() -> None:
    assert _t(21.0, -2.0) == 19.0


def test_never_below_min_temp() -> None:
    assert _t(18.0, -2.0) == 17.0


def test_schedule_already_below_min_temp_is_left_alone() -> None:
    """Night setback at 15 °C: no deeper setback, and not raised to 17 either."""
    assert _t(15.0, -2.0) == 15.0


def test_preheat_is_capped() -> None:
    assert _t(21.0, 0.5) == 21.5
    assert _t(21.0, 3.0) == 22.5
    assert _t(21.0, 0.5, max_above_scheduled=0.0) == 21.0


def test_rounding_goes_toward_the_schedule() -> None:
    # 20.7 - 2 = 18.7 -> 19.0 with a 0.5 step (setback never deeper than planned)
    assert _t(20.7, -2.0) == 19.0
    # 20.7 + 0.5 = 21.2 -> 21.0 (pre-heat never higher than planned)
    assert _t(20.7, 0.5) == 21.0
    assert _t(21.0, -1.5, step=1.0) == 20.0


def test_rounding_keeps_floor() -> None:
    assert _t(19.0, -2.0, min_temp=17.2) == 17.5


@pytest.mark.parametrize(("value", "toward", "expected"), [(18.74, 21, 19.0), (21.26, 21, 21.0), (19.0, 21, 19.0)])
def test_round_to_step(value: float, toward: float, expected: float) -> None:
    assert round_to_step(value, 0.5, toward=toward) == expected


def test_off_grid_schedule_is_never_crossed() -> None:
    """Found by the property tests: 19.5 °C with a 1 °C step must not become 20."""
    assert _t(19.5, 0.0, step=1.0) == 19.5
    assert _t(19.5, 0.5, step=1.0, max_above_scheduled=0.0) == 19.5
    assert _t(19.5, -2.0, step=1.0) == 18.0  # 17.5 rounds toward 19.5
    assert round_to_step(21.0, 1.0, toward=19.5) == 21.0
    assert round_to_step(19.6, 1.0, toward=19.5) == 19.5


def test_zero_step_means_no_rounding() -> None:
    assert round_to_step(18.74, 0, toward=21) == 18.74


def test_setback_smaller_than_step_disappears() -> None:
    assert _t(21.0, -0.5, step=1.0) == 21.0


def test_preheat_on_schedule_below_min_temp() -> None:
    """min_temp is a floor for setbacks only; pre-heat stays relative to schedule."""
    assert _t(15.0, 0.5) == 15.5

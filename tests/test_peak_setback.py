"""Peak setback planner: concrete scenarios."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from custom_components.thermoshift.planner import (
    DayDecision,
    PeakSetbackOptions,
    PeakSetbackPlanner,
    PlanRequest,
    StepReason,
    Window,
)
from custom_components.thermoshift.price_source import PriceSlot

from .planner_helpers import AMS, Q, day_bounds, hourly_day, local, quarter_slots, request

# Typical winter day: morning bump, evening peak 17-19h.
DEC3 = [
    0.43, 0.42, 0.42, 0.41, 0.40, 0.40, 0.47, 0.81, 1.05, 1.02, 0.89, 0.84,
    0.86, 0.94, 1.05, 1.14, 1.19, 1.22, 1.23, 1.07, 0.82, 0.63, 0.54, 0.49,
]
D3 = date(2026, 12, 3)


def _planner(**options) -> PeakSetbackPlanner:
    options.setdefault("only_during_comfort", False)
    return PeakSetbackPlanner(PeakSetbackOptions(**options))


def _plan(prices, **options):
    return _planner(**options).plan(request(prices))


def _w(h1: int, h2: int, day: int = 3, m1: int = 0, m2: int = 0) -> Window:
    end_day = day + 1 if h2 == 24 else day
    return Window(local(2026, 12, day, h1, m1), local(2026, 12, end_day, h2 % 24, m2))


# --- selection ------------------------------------------------------------------


def test_contiguous_picks_most_expensive_two_hours() -> None:
    plan = _plan(hourly_day(2026, 12, 3, DEC3))
    assert plan.peak_windows == (_w(17, 19),)
    assert plan.days == {D3: DayDecision(peaks=(_w(17, 19),), complete=True)}
    peak = [s for s in plan.steps if s.reason is StepReason.PEAK]
    assert len(peak) == 8 and all(s.offset == -2.0 for s in peak)


@pytest.mark.parametrize("hours", [1, 1.5, 2, 3, 6])
def test_peak_hours_per_day(hours: float) -> None:
    plan = _plan(hourly_day(2026, 12, 3, DEC3), peak_hours_per_day=hours)
    assert sum(1 for s in plan.steps if s.reason is StepReason.PEAK) == hours * 4


def test_non_contiguous_picks_the_most_expensive_blocks() -> None:
    prices = [0.2] * 24
    prices[8], prices[18] = 1.0, 0.9  # two separate spikes
    plan = _plan(hourly_day(2026, 12, 3, prices), contiguous=False)
    assert plan.peak_windows == (_w(8, 9), _w(18, 19))


def test_contiguous_with_two_spikes_picks_one_window() -> None:
    prices = [0.2] * 24
    prices[8], prices[18] = 1.0, 0.9
    (window,) = _plan(hourly_day(2026, 12, 3, prices)).peak_windows
    assert window.end - window.start == timedelta(hours=2)
    assert window.contains(local(2026, 12, 3, 8))


def test_flat_prices_give_no_setback() -> None:
    plan = _plan(hourly_day(2026, 12, 3, [0.25] * 24))
    assert plan.peak_windows == ()
    assert plan.days == {D3: DayDecision(complete=True)}  # decided: nothing to do
    assert all(s.offset == 0 for s in plan.steps)


def test_small_spread_below_threshold_gives_no_setback() -> None:
    prices = [0.25] * 24
    prices[18] = 0.27  # window avg 0.26 vs day avg ~0.251: below 0.02
    assert _plan(hourly_day(2026, 12, 3, prices)).peak_windows == ()
    assert _plan(hourly_day(2026, 12, 3, prices), min_price_difference=0).peak_windows != ()


def test_fifteen_minute_prices_use_aligned_blocks() -> None:
    start, _ = day_bounds(2026, 12, 3)
    prices = [0.2] * 96
    prices[41:46] = [0.9, 1.1, 1.0, 1.2, 0.8]
    plan = _plan(quarter_slots(start, prices), peak_hours_per_day=1)
    # Blocks are 30-min aligned: 10:30-11:30 (avg 1.05) beats 10:15-11:15.
    assert plan.peak_windows == (Window(start + 42 * Q, start + 46 * Q),)


def test_alternating_quarter_hours_never_change_faster_than_30_min() -> None:
    start, _ = day_bounds(2026, 12, 3)
    prices = [0.2] * 96
    for i in range(68, 84, 2):  # expensive every other quarter, 17:00-21:00
        prices[i] = 1.5
    plan = _plan(quarter_slots(start, prices), contiguous=False)
    changes = [b.start for a, b in zip(plan.steps, plan.steps[1:]) if a.offset != b.offset]
    assert all(b - a >= timedelta(minutes=30) for a, b in zip(changes, changes[1:]))


def test_window_never_spans_a_price_gap() -> None:
    start, _ = day_bounds(2026, 12, 3)
    prices = [PriceSlot(s.start, s.end, 1.0 if 70 <= i < 78 else 0.2)
              for i, s in enumerate(quarter_slots(start, [0.0] * 96))]
    del prices[73:75]  # a 30-min hole inside the expensive block
    plan = _plan(prices, peak_hours_per_day=1)
    known = {s.start for s in prices}
    for window in plan.peak_windows:
        t = window.start
        while t < window.end:
            assert t in known
            t += Q


def test_short_data_shrinks_the_window() -> None:
    start, _ = day_bounds(2026, 12, 3)
    prices = quarter_slots(start + timedelta(hours=20), [0.9, 0.8, 0.1])  # 45 min only
    plan = _plan(prices, peak_hours_per_day=2)
    # Only one complete 30-min block exists.
    assert plan.peak_windows == (_w(20, 20, m2=30),)


@pytest.mark.parametrize(("day", "hours"), [((2026, 3, 29), 23), ((2026, 10, 25), 25)])
def test_dst_days(day: tuple[int, int, int], hours: int) -> None:
    prices = [0.2] * hours
    prices[hours - 6] = prices[hours - 5] = 1.0  # 2 h, 5-6 h before midnight
    (window,) = _plan(hourly_day(*day, prices)).peak_windows
    _, end = day_bounds(*day)
    assert window.start == end - timedelta(hours=6)
    assert window.end - window.start == timedelta(hours=2)


# --- comfort ------------------------------------------------------------------------


def test_only_during_comfort_ignores_expensive_night() -> None:
    prices = [0.2] * 24
    prices[2] = 5.0
    prices[18] = 1.0
    comfort = [_w(7, 22)]
    planner = PeakSetbackPlanner(PeakSetbackOptions(peak_hours_per_day=1))
    plan = planner.plan(request(hourly_day(2026, 12, 3, prices), comfort=comfort))
    assert plan.peak_windows == (_w(18, 19),)


def test_no_comfort_slots_means_no_peak() -> None:
    plan = PeakSetbackPlanner().plan(request(hourly_day(2026, 12, 3, DEC3), comfort=[]))
    assert plan.peak_windows == ()
    assert all(s.offset == 0 for s in plan.steps)


def test_split_comfort_windows() -> None:
    comfort = [_w(6, 9), _w(16, 22)]
    planner = PeakSetbackPlanner(PeakSetbackOptions(peak_hours_per_day=3))
    plan = planner.plan(request(hourly_day(2026, 12, 3, DEC3), comfort=comfort))
    assert plan.peak_windows == (_w(16, 19),)


# --- recovery ---------------------------------------------------------------------------


def test_recovery_is_gradual() -> None:
    plan = _plan(hourly_day(2026, 12, 3, DEC3))
    after = [s for s in plan.steps if s.start >= local(2026, 12, 3, 19)][:10]
    assert [s.offset for s in after] == [-1.5, -1.5, -1.0, -1.0, -0.5, -0.5, 0, 0, 0, 0]
    assert [s.reason for s in after[:6]] == [StepReason.RECOVERY] * 6


def test_recovery_respects_custom_step_and_interval() -> None:
    plan = _plan(
        hourly_day(2026, 12, 3, DEC3),
        setback_delta=1.0,
        recovery_interval=timedelta(minutes=15),
    )
    after = [s for s in plan.steps if s.start >= local(2026, 12, 3, 19)][:3]
    assert [s.offset for s in after] == [-0.5, 0, 0]


def test_recovery_continues_beyond_the_price_data() -> None:
    prices = [0.2] * 24
    prices[22] = prices[23] = 1.0  # peak 22-24, tomorrow not published yet
    plan = _plan(hourly_day(2026, 12, 3, prices))
    beyond = [s for s in plan.steps if s.start >= local(2026, 12, 4, 0)]
    assert [s.offset for s in beyond] == [-1.5, -1.5, -1.0, -1.0, -0.5, -0.5]
    assert all(s.price is None and s.reason is StepReason.RECOVERY for s in beyond)
    assert plan.step_at(local(2026, 12, 4, 0, 30)).offset == -1.0
    assert plan.step_at(local(2026, 12, 4, 1)).offset == -0.5


def test_setbacks_of_two_days_do_not_merge_across_midnight() -> None:
    day1 = [0.2] * 24
    day1[22] = day1[23] = 1.0
    day2 = [0.2] * 24
    day2[0] = day2[1] = 1.0
    day2[5] = 0.5
    plan = _plan(hourly_day(2026, 12, 3, day1) + hourly_day(2026, 12, 4, day2))
    first, second = plan.peak_windows
    assert first == _w(22, 24)
    # Day 2 can only start after day 1's 2-hour recovery.
    assert second.start >= local(2026, 12, 4, 2)
    longest = max(
        (b.end - a.start for a, b in _setback_runs(plan.steps)), default=timedelta(0)
    )
    assert longest <= timedelta(hours=2)


def _setback_runs(steps):
    runs, current = [], []
    for s in steps:
        if s.reason is StepReason.PEAK:
            current.append(s)
        elif current:
            runs.append((current[0], current[-1]))
            current = []
    if current:
        runs.append((current[0], current[-1]))
    return runs


# --- pre-heat ---------------------------------------------------------------------------


def test_preheat_needs_a_real_price_difference() -> None:
    # 16-17h costs 1.19, the peak averages 1.225: 0.035 cheaper.
    plan = _plan(hourly_day(2026, 12, 3, DEC3), preheat_before_peak=True, min_price_difference=0.05)
    assert not any(s.reason is StepReason.PREHEAT for s in plan.steps)

    plan = _plan(hourly_day(2026, 12, 3, DEC3), preheat_before_peak=True)
    pre = [s for s in plan.steps if s.reason is StepReason.PREHEAT]
    assert [s.start for s in pre] == [local(2026, 12, 3, 16) + i * Q for i in range(4)]
    assert all(s.offset == 0.5 for s in pre)


def test_no_preheat_outside_comfort() -> None:
    prices = [0.2] * 24
    prices[17] = 1.0
    comfort = [_w(17, 22)]
    planner = PeakSetbackPlanner(PeakSetbackOptions(preheat_before_peak=True, peak_hours_per_day=1))
    plan = planner.plan(request(hourly_day(2026, 12, 3, prices), comfort=comfort))
    assert plan.peak_windows == (_w(17, 18),)
    assert not any(s.reason is StepReason.PREHEAT for s in plan.steps)


# --- stability (the window must not move) ------------------------------------------------


def _future_only(prices, now):
    return [s for s in prices if s.end > now]


def test_window_does_not_move_when_past_prices_drop_out() -> None:
    """Sensors that only list upcoming prices: falling evening prices would
    otherwise drag the window along with 'now'."""
    prices = hourly_day(2026, 12, 3, DEC3)
    planner = _planner()
    first = planner.plan(request(prices, now=local(2026, 12, 3, 0)))
    previous = first.days
    for hour in (17, 18, 19, 20):
        now = local(2026, 12, 3, hour)
        plan = planner.plan(PlanRequest(_future_only(prices, now), AMS, now, previous=previous))
        assert plan.peak_windows == (_w(17, 19),), hour
        previous = plan.days
    # Without the previous plan the window would indeed drift.
    now = local(2026, 12, 3, 18)
    drifted = planner.plan(PlanRequest(_future_only(prices, now), AMS, now))
    assert drifted.peak_windows != (_w(17, 19),)


def test_peak_continues_after_restart_with_future_only_prices() -> None:
    prices = hourly_day(2026, 12, 3, DEC3)
    planner = _planner()
    previous = planner.plan(request(prices, now=local(2026, 12, 3, 0))).days
    now = local(2026, 12, 3, 18)
    plan = planner.plan(PlanRequest(_future_only(prices, now), AMS, now, previous=previous))
    assert plan.step_at(now).reason is StepReason.PEAK
    assert plan.step_at(local(2026, 12, 3, 19)).reason is StepReason.RECOVERY


def test_appending_tomorrow_keeps_today() -> None:
    planner = _planner()
    today = hourly_day(2026, 12, 3, DEC3)
    first = planner.plan(request(today, now=local(2026, 12, 3, 13)))
    both = today + hourly_day(2026, 12, 4, DEC3[::-1])
    second = planner.plan(
        PlanRequest(both, AMS, local(2026, 12, 3, 14), previous=first.days)
    )
    assert second.days[D3] == first.days[D3]
    assert second.days[date(2026, 12, 4)].peaks == (_w(5, 7, day=4),)


def test_tomorrow_is_reselected_until_it_begins() -> None:
    planner = _planner()
    day2 = hourly_day(2026, 12, 4, DEC3)
    stale = {date(2026, 12, 4): DayDecision(peaks=(_w(1, 3, day=4),), complete=True)}
    plan = planner.plan(PlanRequest(day2, AMS, local(2026, 12, 3, 20), previous=stale))
    assert plan.peak_windows == (_w(17, 19, day=4),)
    # Once the day has begun, the earlier decision stands.
    plan = planner.plan(PlanRequest(day2, AMS, local(2026, 12, 4, 0), previous=stale))
    assert plan.peak_windows == (_w(1, 3, day=4),)


def test_decided_no_setback_day_stays_decided() -> None:
    planner = _planner()
    previous = {D3: DayDecision(complete=True)}
    plan = planner.plan(PlanRequest(hourly_day(2026, 12, 3, DEC3), AMS, local(2026, 12, 3, 12),
                                    previous=previous))
    assert plan.peak_windows == ()


# --- misc ---------------------------------------------------------------------------------


def test_plan_helpers() -> None:
    plan = _plan(hourly_day(2026, 12, 3, DEC3))
    assert plan.peak_active(local(2026, 12, 3, 17, 30))
    assert not plan.peak_active(local(2026, 12, 3, 19))
    assert plan.step_at(local(2026, 12, 3, 17, 50)).reason is StepReason.PEAK
    assert plan.from_moment(local(2026, 12, 3, 23, 50))[0].start == local(2026, 12, 3, 23, 45)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"setback_delta": 0.4},
        {"setback_delta": 4.5},
        {"peak_hours_per_day": 0.5},
        {"peak_hours_per_day": 7},
        {"peak_hours_per_day": 1.25},  # not a multiple of 30 min
        {"recovery_step": 0},
        {"recovery_interval": timedelta(minutes=20)},
        {"recovery_interval": timedelta(minutes=45)},
        {"preheat_delta": 2.5},
        {"preheat_minutes": 45},
        {"min_price_difference": -0.01},
    ],
)
def test_option_ranges(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        PeakSetbackOptions(**kwargs)


def test_naive_times_are_rejected() -> None:
    from datetime import datetime

    with pytest.raises(ValueError):
        PlanRequest([], AMS, datetime(2026, 12, 3))
    with pytest.raises(ValueError):
        Window(datetime(2026, 12, 3), datetime(2026, 12, 3, 1))


def test_empty_prices() -> None:
    plan = PeakSetbackPlanner().plan(request([]))
    assert plan.steps == () and plan.peak_windows == ()


def test_preheat_is_frozen_with_the_day() -> None:
    """Pre-heat must not vanish when its first quarter-hour drops out of the data."""
    prices = list(DEC3)
    prices[16] = 0.9
    day = hourly_day(2026, 12, 3, prices)
    planner = _planner(preheat_before_peak=True)
    first = planner.plan(request(day, now=local(2026, 12, 3, 0)))
    assert first.preheat_windows == (_w(16, 17),)
    now = local(2026, 12, 3, 16, 20)
    later = planner.plan(PlanRequest(_future_only(day, now), AMS, now, previous=first.days))
    assert later.preheat_windows == (_w(16, 17),)
    assert later.step_at(now).reason is StepReason.PREHEAT


# --- second review: partial data, pruning, local alignment, holes ---------------------------


def test_short_horizon_sensor_still_finds_the_evening_peak() -> None:
    """A sensor showing only the next 12 h must not freeze the morning bump."""
    day = hourly_day(2026, 12, 3, DEC3)
    planner = _planner()
    previous = None
    now = local(2026, 12, 3, 0)
    applied = {}
    while now < local(2026, 12, 4, 0):
        visible = [s for s in day if now < s.end and s.start < now + timedelta(hours=12)]
        plan = planner.plan(PlanRequest(visible, AMS, now, previous=previous))
        step = plan.step_at(now)
        applied[now] = step.reason if step else None
        previous = plan.days
        now += timedelta(minutes=15)
    assert applied[local(2026, 12, 3, 17, 30)] is StepReason.PEAK
    assert plan.days[D3].complete is False


def test_complete_flag() -> None:
    assert _plan(hourly_day(2026, 12, 3, DEC3)).days[D3].complete
    partial = hourly_day(2026, 12, 3, DEC3)[:-4]  # last hour missing
    assert not _plan(partial).days[D3].complete


def test_days_are_pruned() -> None:
    planner = _planner()
    previous = None
    for d in range(30):
        prices = hourly_day(2026, 11, 1 + d, DEC3) if d < 29 else hourly_day(2026, 11, 30, DEC3)
        now = local(2026, 11, 1 + d, 12)
        plan = planner.plan(PlanRequest(prices, AMS, now, previous=previous))
        previous = plan.days
    assert len(plan.days) <= 2
    assert all(s.end > local(2026, 11, 30, 0) for s in plan.steps if s.price is None)


def test_yesterday_is_kept_while_its_recovery_reaches_today() -> None:
    day1 = [0.2] * 24
    day1[22] = day1[23] = 1.0
    planner = _planner()
    first = planner.plan(request(hourly_day(2026, 12, 3, day1), now=local(2026, 12, 3, 12)))
    now = local(2026, 12, 4, 0, 30)
    plan = planner.plan(PlanRequest(hourly_day(2026, 12, 4, [0.2] * 24), AMS, now, previous=first.days))
    assert D3 in plan.days
    assert plan.step_at(now).reason is StepReason.RECOVERY


def test_blocks_align_to_local_time_in_half_hour_zones() -> None:
    from zoneinfo import ZoneInfo

    kolkata = ZoneInfo("Asia/Kolkata")
    start = datetime_local(2026, 12, 3, 0, kolkata)
    prices = quarter_slots(start, [1.0 if 72 <= i < 80 else 0.2 for i in range(96)])  # 18-20 local
    planner = _planner(recovery_interval=timedelta(minutes=60))
    plan = planner.plan(PlanRequest(prices, kolkata, start))
    assert plan.peak_windows == (
        Window(datetime_local(2026, 12, 3, 18, kolkata), datetime_local(2026, 12, 3, 20, kolkata)),
    )


def datetime_local(y, m, d, h, tz):
    from datetime import UTC, datetime

    return datetime(y, m, d, h, tzinfo=tz).astimezone(UTC)


def test_frozen_peak_has_no_holes_when_prices_are_missing() -> None:
    day = hourly_day(2026, 12, 3, DEC3)
    planner = _planner()
    first = planner.plan(request(day, now=local(2026, 12, 3, 12)))
    holey = [s for s in day if not local(2026, 12, 3, 17, 30) <= s.start < local(2026, 12, 3, 18, 30)]
    now = local(2026, 12, 3, 17, 15)
    plan = planner.plan(PlanRequest(holey, AMS, now, previous=first.days))
    for minute in (30, 45, 60, 75):
        step = plan.step_at(local(2026, 12, 3, 17) + timedelta(minutes=minute))
        assert step is not None and step.reason is StepReason.PEAK and step.price is None


def test_no_synthetic_steps_in_the_past() -> None:
    day = hourly_day(2026, 12, 3, DEC3)
    planner = _planner()
    first = planner.plan(request(day, now=local(2026, 12, 3, 12)))
    now = local(2026, 12, 3, 23)
    plan = planner.plan(PlanRequest([s for s in day if s.end > now], AMS, now, previous=first.days))
    assert all(s.end > now for s in plan.steps)

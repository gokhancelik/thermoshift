"""Property-style tests: invariants over many random price series (seeded).

Random data includes price gaps, one or two comfort windows per day and the
DST weekends. The checks are written independently of the planner's code.
"""

from __future__ import annotations

import random
from collections import defaultdict
from datetime import datetime, timedelta

import pytest

from custom_components.thermoshift.planner import (
    PeakSetbackOptions,
    PeakSetbackPlanner,
    PlanRequest,
    StepReason,
    Window,
    compute_target,
)

from .planner_helpers import AMS, Q, local, random_days, request

SEEDS = range(80)
START_DAYS = [(2026, 3, 28), (2026, 10, 24), (2026, 12, 3)]  # include DST weekends


def _random_options(rng: random.Random) -> PeakSetbackOptions:
    interval = rng.choice([15, 30, 60])
    hours = rng.choice([h for h in (1, 1.5, 2, 3, 4, 6) if (h * 60) % interval == 0])
    return PeakSetbackOptions(
        setback_delta=rng.choice([0.5, 1.0, 1.5, 2.0, 3.0, 4.0]),
        peak_hours_per_day=hours,
        contiguous=rng.random() < 0.6,
        only_during_comfort=rng.random() < 0.5,
        preheat_before_peak=rng.random() < 0.5,
        preheat_minutes=interval * rng.choice([1, 2, 4]),
        min_price_difference=rng.choice([0.0, 0.02, 0.1]),
        recovery_interval=timedelta(minutes=interval),
    )


def _random_comfort(rng: random.Random, first: tuple[int, int, int], days: int) -> list[Window]:
    windows = []
    for d in range(days):
        day = (first[0], first[1], first[2] + d)
        if rng.random() < 0.5:
            windows.append(Window(local(*day, rng.choice([6, 7])), local(*day, rng.choice([21, 22, 23]))))
        else:  # morning + evening
            windows.append(Window(local(*day, 6), local(*day, rng.choice([8, 9]))))
            windows.append(Window(local(*day, rng.choice([16, 17])), local(*day, 22)))
    return windows


def _with_gaps(rng: random.Random, prices):
    if rng.random() < 0.5:
        return prices
    return [p for p in prices if rng.random() > 0.05]


def _scenario(seed: int):
    rng = random.Random(seed)
    first = rng.choice(START_DAYS)
    days = rng.choice([1, 2])
    prices = _with_gaps(rng, random_days(rng, first, days))
    opts = _random_options(rng)
    comfort = _random_comfort(rng, first, days)
    return rng, prices, opts, comfort


def _blocks(prices, interval: timedelta):
    """Complete, clock-aligned blocks: start -> average price (independent impl)."""
    epoch = datetime(1970, 1, 1, tzinfo=prices[0].start.tzinfo) if prices else None
    groups = defaultdict(list)
    for p in prices:
        groups[p.start - (p.start - epoch) % interval].append(p.price)
    need = interval // Q
    return {start: sum(v) / len(v) for start, v in groups.items() if len(v) == need}


@pytest.mark.parametrize("seed", SEEDS)
def test_invariants(seed: int) -> None:
    rng, prices, opts, comfort = _scenario(seed)
    planner = PeakSetbackPlanner(opts)
    plan = planner.plan(request(prices, comfort=comfort))
    interval = opts.recovery_interval
    recovery = planner.recovery_duration

    # Every price slot has a step with its price; extra steps are recovery only.
    by_start = {s.start: s for s in plan.steps}
    for p in prices:
        assert by_start[p.start].price == p.price
    known = {p.start for p in prices}
    for s in plan.steps:
        if s.start not in known:
            assert s.price is None and s.reason is StepReason.RECOVERY

    # Offsets stay inside [-setback, +preheat] and match their reason.
    for step in plan.steps:
        assert -opts.setback_delta <= step.offset <= opts.preheat_delta
        expected = {
            StepReason.PEAK: lambda o: o == -opts.setback_delta,
            StepReason.RECOVERY: lambda o: -opts.setback_delta < o < 0,
            StepReason.PREHEAT: lambda o: opts.preheat_before_peak and o == opts.preheat_delta,
            StepReason.NORMAL: lambda o: o == 0,
        }[step.reason]
        assert expected(step.offset), step

    # Setpoint changes happen only on interval boundaries -> never closer.
    # Where the plan has no step (a price gap) the controller uses the plain
    # schedule, i.e. offset 0.
    if plan.steps:
        epoch = datetime(1970, 1, 1, tzinfo=plan.steps[0].start.tzinfo)
        offsets = {s.start: s.offset for s in plan.steps}
        t, last = plan.steps[0].start, 0.0
        while t <= plan.steps[-1].start + Q:
            offset = offsets.get(t, 0.0)
            if offset != last:
                assert (t - epoch) % interval == timedelta(0), (t, last, offset)
            last, t = offset, t + Q

    def eligible(start: datetime) -> bool:
        end = start + interval
        return not opts.only_during_comfort or any(w.start <= start and end <= w.end for w in comfort)

    blocks = _blocks(prices, interval)
    wanted = int(timedelta(hours=opts.peak_hours_per_day) / interval)
    previous_end = None
    for day in sorted(plan.days):
        windows = plan.days[day].peaks
        day_blocks = {s: p for s, p in blocks.items() if s.astimezone(AMS).date() == day}
        day_prices = [p.price for p in prices if p.start.astimezone(AMS).date() == day]
        day_avg = sum(day_prices) / len(day_prices)
        cooldown = previous_end + recovery if previous_end else None
        candidates = {
            s: p for s, p in day_blocks.items()
            if eligible(s) and (cooldown is None or s >= cooldown)
        }
        chosen = []
        for w in windows:
            t = w.start
            while t < w.end:
                assert t in candidates, "set back outside an eligible complete block"
                chosen.append(t)
                t += interval
        assert len(chosen) <= wanted
        threshold = day_avg + opts.min_price_difference - 1e-9

        if opts.contiguous:
            assert len(windows) <= 1
            if windows:
                avg = sum(candidates[t] for t in chosen) / len(chosen)
                assert avg >= threshold
                # No other gap-free run of the same length is more expensive.
                for s in candidates:
                    run = [s + k * interval for k in range(len(chosen))]
                    if all(t in candidates for t in run):
                        assert sum(candidates[t] for t in run) <= sum(candidates[t] for t in chosen) + 1e-9
            else:
                # Either no candidates, or the best run is too cheap to bother.
                for s in candidates:
                    run = [s + k * interval for k in range(wanted)]
                    if all(t in candidates for t in run):
                        assert sum(candidates[t] for t in run) / wanted < threshold + 1e-9
        else:
            assert all(candidates[t] >= threshold for t in chosen)
            others = [p for s, p in candidates.items() if s not in chosen and p >= threshold]
            if len(chosen) < wanted:
                assert not others
            elif chosen and others:
                assert min(candidates[t] for t in chosen) >= max(others) - 1e-9

        if windows:
            previous_end = max(w.end for w in windows)


@pytest.mark.parametrize("seed", SEEDS)
def test_window_is_stable_when_past_prices_drop_out(seed: int) -> None:
    """Complete days never change; once a window has started it stays."""
    rng, prices, opts, comfort = _scenario(seed)
    planner = PeakSetbackPlanner(opts)
    now0 = prices[0].start
    first = planner.plan(request(prices, now=now0, comfort=comfort))
    previous, prev_plan = first.days, first
    now = now0
    for _ in range(4):  # re-plan a few times, moving forward
        now += timedelta(minutes=15 * rng.randint(1, 40))
        future = [p for p in prices if p.end > now]
        plan = planner.plan(PlanRequest(future, AMS, now, comfort_windows=comfort, previous=previous))
        for day, decision in prev_plan.days.items():
            started = any(w.start <= now for w in decision.peaks + decision.preheats)
            if decision.complete and day <= now.astimezone(AMS).date() or started:
                assert plan.days.get(day, decision) == decision, day
            if day in first.days and first.days[day].complete:
                assert plan.days.get(day, first.days[day]) == first.days[day], day
        # Inside a started window, what is applied now doesn't change.
        before, after = prev_plan.step_at(now), plan.step_at(now)
        if before is not None and before.reason in (StepReason.PEAK, StepReason.PREHEAT, StepReason.RECOVERY):
            assert after is not None and before.offset == after.offset
        previous, prev_plan = plan.days, plan


@pytest.mark.parametrize("seed", SEEDS)
def test_targets_respect_bounds(seed: int) -> None:
    rng, prices, opts, comfort = _scenario(seed)
    plan = PeakSetbackPlanner(opts).plan(request(prices, comfort=comfort))
    min_temp = rng.choice([15.0, 16.5, 17.0, 18.0])
    max_above = rng.choice([0.0, 1.0, 1.5])
    step = rng.choice([0.1, 0.5, 1.0])
    for scheduled in (14.0, 17.0, 19.5, 21.0, 22.3):
        for s in plan.steps:
            t = compute_target(scheduled, s.offset, min_temp=min_temp,
                               max_above_scheduled=max_above, step=step)
            assert t <= scheduled + max_above + 1e-9
            if s.offset < 0:
                assert min(min_temp, scheduled) - 1e-9 <= t <= scheduled + 1e-9
            elif s.offset > 0:
                assert t >= scheduled - 1e-9
            else:
                assert t == scheduled

"""Peak setback planner.

Lowers the room target during the most expensive hours of each local
calendar day, then restores it gradually. Predictable and easy to explain.

Time is handled in **blocks** of ``recovery_interval`` (15, 30 or 60 min,
default 30), aligned to local midnight. Peaks, recovery steps and pre-heat all start and end
on block boundaries, so two setpoint changes are never closer together than
one block (heat-pump compressor protection). A block counts only when all
its 15-minute prices are known.

Per local day:

1. **Frozen once begun.** If ``request.previous`` holds a decision for a day
   that has begun, or one of whose windows has started, it is reused, so the
   window never moves when past prices drop out of the sensor or tomorrow is
   appended.
2. Otherwise, eligible blocks: complete, inside a comfort window when
   ``only_during_comfort`` is set, and not within the previous day's recovery
   (so setbacks of two days never merge across midnight).
3. ``contiguous``: the most expensive run of consecutive eligible blocks of
   ``peak_hours_per_day`` (shorter if no run is that long). Otherwise the most
   expensive blocks anywhere. Windows or blocks whose average price doesn't
   beat the day's average by ``min_price_difference`` are dropped, so a
   flat-price day gets no setback.
4. Peak: ``-setback_delta``. After each window the offset rises by
   ``recovery_step`` per block until it is back to 0, also beyond the end of
   the price data (steps with ``price=None``).
5. Optional pre-heat: ``+preheat_delta`` in eligible blocks within
   ``preheat_minutes`` before a window that are at least
   ``min_price_difference`` cheaper than the window's average. Pre-heat is
   part of the day's decision, so it is frozen together with the peaks.
   With ``only_during_comfort``, pre-heat blocks must be inside comfort too,
   so a peak that starts exactly when comfort starts gets no pre-heat.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from ..price_source import STEP, PriceSlot
from .models import (
    DayDecision,
    PeakSetbackOptions,
    Plan,
    PlanRequest,
    PlanStep,
    StepReason,
    Window,
)

NAME = "peak_setback"


@dataclass(frozen=True, slots=True)
class _Block:
    day: date  # local calendar day
    start: datetime
    end: datetime
    price: float  # average


class PeakSetbackPlanner:
    name = NAME

    def __init__(self, options: PeakSetbackOptions | None = None) -> None:
        self.options = options or PeakSetbackOptions()

    @property
    def recovery_duration(self) -> timedelta:
        opts = self.options
        return math.ceil(opts.setback_delta / opts.recovery_step - 1e-9) * opts.recovery_interval

    def plan(self, request: PlanRequest) -> Plan:
        slots = sorted(request.prices, key=lambda s: s.start)
        days = self._decide_days(slots, request)
        peaks = [w for day in sorted(days) for w in days[day].peaks]
        preheats = [w for day in sorted(days) for w in days[day].preheats]
        steps = self._steps(slots, peaks, preheats, request.now)
        return Plan(steps=steps, days=self._prune(days, request))

    def _prune(self, days: dict[date, DayDecision], request: PlanRequest) -> dict[date, DayDecision]:
        """Drop past days that can no longer affect anything.

        A past day stays while its last peak's recovery reaches into today,
        because today's cooldown depends on it.
        """
        today = request.now.astimezone(request.tz).date()
        today_start = _day_bounds(today, request.tz)[0]
        return {
            day: decision
            for day, decision in days.items()
            if day >= today
            or (
                decision.peaks
                and max(w.end for w in decision.peaks) + self.recovery_duration > today_start
            )
        }

    # --- per-day decisions ------------------------------------------------------

    def _decide_days(
        self, slots: list[PriceSlot], request: PlanRequest
    ) -> dict[date, DayDecision]:
        tz = request.tz
        size = self.options.recovery_interval
        blocks = _blocks(slots, size, tz)
        blocks_by_day: dict[date, list[_Block]] = defaultdict(list)
        for block in blocks:
            blocks_by_day[block.day].append(block)
        slots_by_day: dict[date, list[PriceSlot]] = defaultdict(list)
        for slot in slots:
            slots_by_day[slot.start.astimezone(tz).date()].append(slot)

        today = request.now.astimezone(tz).date()
        # A decision is frozen once any of its windows has started (a pre-heat
        # or peak may begin the evening before), or once its day has begun if
        # it was made from the complete day. A decision from partial data
        # (short-horizon sensor, late last hour) keeps being re-made until a
        # window starts, so it can still find the day's real peak.
        frozen = {
            day: decision
            for day, decision in (request.previous or {}).items()
            if (day <= today and decision.complete)
            or any(w.start <= request.now for w in decision.peaks + decision.preheats)
        }

        decided: dict[date, DayDecision] = {}
        all_peaks: list[Window] = []
        for day in sorted(set(blocks_by_day) | set(frozen)):
            if day in frozen:
                decision = frozen[day]
            else:
                previous_end = max((w.end for w in all_peaks), default=None)
                cooldown_end = previous_end + self.recovery_duration if previous_end else None
                candidates = [
                    b for b in blocks_by_day[day]
                    if self._eligible(b, request)
                    and (cooldown_end is None or b.start >= cooldown_end)
                ]
                day_avg = _average(s.price for s in slots_by_day[day])
                peaks = self._select(candidates, day_avg)
                preheats = self._preheat(blocks, slots, request, peaks, all_peaks + list(peaks))
                start, end = _day_bounds(day, tz)
                complete = len(blocks_by_day[day]) == (end - start) // size
                decision = DayDecision(peaks, preheats, complete)
            decided[day] = decision
            all_peaks.extend(decision.peaks)
        return decided

    def _select(self, candidates: list[_Block], day_avg: float) -> tuple[Window, ...]:
        opts = self.options
        wanted = int(timedelta(hours=opts.peak_hours_per_day) / opts.recovery_interval)
        threshold = day_avg + opts.min_price_difference - 1e-12
        if opts.contiguous:
            run = _best_run(candidates, wanted)
            if not run or _average(b.price for b in run) < threshold:
                return ()
            chosen = run
        else:
            ranked = sorted(candidates, key=lambda b: (-b.price, b.start))
            chosen = sorted(
                (b for b in ranked[:wanted] if b.price >= threshold), key=lambda b: b.start
            )
        return tuple(_merge(chosen))

    def _eligible(self, block: _Block, request: PlanRequest) -> bool:
        if not self.options.only_during_comfort or request.comfort_windows is None:
            return True
        return any(
            w.start <= block.start and block.end <= w.end for w in request.comfort_windows
        )

    # --- pre-heat -------------------------------------------------------------------

    def _preheat(
        self,
        blocks: list[_Block],
        slots: list[PriceSlot],
        request: PlanRequest,
        peaks: tuple[Window, ...],
        all_peaks: list[Window],
    ) -> tuple[Window, ...]:
        """Pre-heat windows for this day's peaks (decided and frozen with them)."""
        opts = self.options
        if not opts.preheat_before_peak or opts.preheat_delta == 0 or not peaks:
            return ()
        lead = timedelta(minutes=opts.preheat_minutes)
        price_at = {s.start: s.price for s in slots}
        recovery = self.recovery_duration
        chosen: list[_Block] = []
        for block in blocks:
            if not self._eligible(block, request):
                continue
            if any(w.start <= block.start < w.end + recovery for w in all_peaks):
                continue  # inside a peak or its recovery
            for window in peaks:
                if not (window.start - lead <= block.start and block.end <= window.start):
                    continue
                window_prices = [
                    price_at[t] for t in _quarters(window.start, window.end) if t in price_at
                ]
                if window_prices and block.price <= _average(window_prices) - opts.min_price_difference:
                    chosen.append(block)
                    break
        return tuple(_merge(chosen))

    # --- steps ------------------------------------------------------------------------

    def _steps(
        self,
        slots: list[PriceSlot],
        windows: list[Window],
        preheats: list[Window],
        now: datetime,
    ) -> tuple[PlanStep, ...]:
        opts = self.options
        prices = {s.start: s.price for s in slots}
        times = set(prices)
        # Decided windows and recovery continue where prices are missing
        # (gaps, end of the data, past slots dropped by the sensor), so the
        # controller never falls back mid-peak. Only current/future quarters.
        synthetic: set[datetime] = set()
        for window in [*windows, *preheats]:
            synthetic.update(_quarters(window.start, window.end))
        for window in windows:
            synthetic.update(
                t
                for t in _quarters(window.end, window.end + self.recovery_duration)
                if self._recovery_offset(t, windows) is not None
            )
        times.update(t for t in synthetic if t + STEP > now)

        steps = []
        for t in sorted(times):
            if any(w.contains(t) for w in windows):
                offset, reason = -opts.setback_delta, StepReason.PEAK
            elif (recovery := self._recovery_offset(t, windows)) is not None:
                offset, reason = recovery, StepReason.RECOVERY
            elif any(w.contains(t) for w in preheats):
                offset, reason = opts.preheat_delta, StepReason.PREHEAT
            else:
                offset, reason = 0.0, StepReason.NORMAL
            steps.append(PlanStep(t, t + STEP, prices.get(t), offset, reason))
        return tuple(steps)

    def _recovery_offset(self, moment: datetime, windows: list[Window]) -> float | None:
        """Lowest recovery offset from any window that ended at or before ``moment``."""
        opts = self.options
        lowest: float | None = None
        for window in windows:
            if moment < window.end:
                continue
            intervals_done = (moment - window.end) // opts.recovery_interval + 1
            offset = -opts.setback_delta + intervals_done * opts.recovery_step
            if offset < 0 and (lowest is None or offset < lowest):
                lowest = offset
        return lowest


def _average(values) -> float:
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def _day_bounds(day: date, tz) -> tuple[datetime, datetime]:
    """UTC start and end of a local calendar day (23, 24 or 25 hours)."""
    nxt = day + timedelta(days=1)
    start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).astimezone(UTC)
    return start, end


def _quarters(start: datetime, end: datetime) -> list[datetime]:
    times, t = [], start
    while t < end:
        times.append(t)
        t += STEP
    return times


def _blocks(slots: Sequence[PriceSlot], size: timedelta, tz) -> list[_Block]:
    """Blocks aligned to local midnight whose 15-min prices are all known.

    Aligning to the local day (not UTC) keeps windows on the local hour in
    zones with a :30 / :45 offset, and blocks never straddle midnight.
    """
    day_starts: dict[date, datetime] = {}
    groups: dict[tuple[date, datetime], list[PriceSlot]] = defaultdict(list)
    for slot in slots:
        day = slot.start.astimezone(tz).date()
        if day not in day_starts:
            day_starts[day] = _day_bounds(day, tz)[0]
        offset = (slot.start - day_starts[day]) // size * size
        groups[(day, day_starts[day] + offset)].append(slot)
    needed = int(size / STEP)
    return [
        _Block(day, start, start + size, _average(s.price for s in group))
        for (day, start), group in sorted(groups.items(), key=lambda item: item[0][1])
        if len({s.start for s in group}) == needed
    ]


def _runs(blocks: Sequence[_Block]) -> list[list[_Block]]:
    runs: list[list[_Block]] = []
    for block in blocks:
        if runs and runs[-1][-1].end == block.start:
            runs[-1].append(block)
        else:
            runs.append([block])
    return runs


def _best_run(blocks: Sequence[_Block], wanted: int) -> list[_Block]:
    """Most expensive run of ``wanted`` consecutive blocks (earliest on ties).

    If no gap-free run is that long, the run shrinks to the longest available.
    """
    runs = _runs(blocks)
    if not runs:
        return []
    length = min(wanted, max(len(run) for run in runs))
    best: list[_Block] = []
    best_sum = -math.inf
    for run in runs:
        for i in range(len(run) - length + 1):
            window = run[i : i + length]
            total = sum(b.price for b in window)
            if total > best_sum + 1e-12:
                best, best_sum = window, total
    return best


def _merge(blocks: Sequence[_Block]) -> list[Window]:
    return [Window(run[0].start, run[-1].end) for run in _runs(blocks)]

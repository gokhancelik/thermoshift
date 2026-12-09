"""The activity record (pure)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.thermoshift.activity import (
    KEEP_DAYS,
    MAX_ENTRIES,
    ActivityLog,
    Adjustment,
    activity_status,
)

AMS = ZoneInfo("Europe/Amsterdam")
ZONE = "climate.living"


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def adj(when: datetime, value: float = 19.0, *, observed: bool = False, status: str = "setback") -> Adjustment:
    return Adjustment(when, ZONE, status, 21.0, value, observed)


def test_status_labels() -> None:
    assert activity_status("disabled") == activity_status("paused") == "restore"
    assert activity_status("setback") == "setback"


def test_days_belong_to_the_local_day() -> None:
    log = ActivityLog()
    log.add(adj(at(8, 22, 30)), AMS)  # 23:30 local on the 8th
    log.add(adj(at(8, 23, 30)), AMS)  # 00:30 local on the 9th
    log.add(adj(at(9, 16, 0), observed=True), AMS)
    now = at(9, 18)
    today = log.today(now, AMS)
    assert [e["time"][:16] for e in today] == ["2026-12-08T23:30", "2026-12-09T16:00"]
    days = log.days(now, AMS, count=3)
    assert [d["date"] for d in days] == ["2026-12-07", "2026-12-08", "2026-12-09"]
    assert [(d["adjustments"], d["observed_adjustments"]) for d in days] == [(0, 0), (1, 0), (1, 1)]


def test_days_lists_every_day_with_peak_minutes() -> None:
    log = ActivityLog()
    log.add_peak_minutes(datetime(2026, 12, 9).date(), 14.6)
    log.add_peak_minutes(datetime(2026, 12, 9).date(), 15.0)
    days = log.days(at(9, 12), AMS)
    assert len(days) == 30 and days[-1]["date"] == "2026-12-09"
    assert days[-1]["peak_minutes"] == 30 and days[0]["peak_minutes"] == 0


def test_the_log_is_bounded() -> None:
    log = ActivityLog()
    for i in range(MAX_ENTRIES + 5):
        log.add(adj(at(9, 0) + timedelta(seconds=i), value=float(i)), AMS)
    assert len(log.entries) == MAX_ENTRIES and log.entries[0].value == 5.0
    # The daily counts don't depend on the cap.
    assert log.days(at(9, 12), AMS)[-1]["adjustments"] == MAX_ENTRIES + 5
    assert log.count_today(at(9, 12), AMS) == MAX_ENTRIES + 5
    now = at(9, 12) + timedelta(days=KEEP_DAYS + 1)
    log.add_peak_minutes(datetime(2026, 12, 9).date(), 10)
    log.add(adj(now), AMS)
    log.prune(now, AMS)
    assert len(log.entries) == 1 and log.peak_minutes == {}
    assert list(log.counts) == [now.astimezone(AMS).date().isoformat()]


def test_round_trip_and_corrupt_data() -> None:
    log = ActivityLog()
    log.add(adj(at(9, 16), observed=True), AMS)
    log.add_peak_minutes(datetime(2026, 12, 9).date(), 12.0)
    again = ActivityLog.from_dict(log.to_dict())
    assert again.entries == log.entries and again.peak_minutes == log.peak_minutes
    assert again.counts == log.counts == {"2026-12-09": {"real": 0, "observed": 1}}
    good = log.to_dict()["entries"][0]
    junk = ActivityLog.from_dict({
        "entries": [good, "x", None, {"time": "nope"}, {**good, "time": "2026-12-09T16:00:00"},
                    {**good, "value": math.nan}, {**good, "value": "abc"}, {**good, "previous": math.inf},
                    {"zone": ZONE}],
        "counts": {"2026-12-09": {"real": 2, "observed": 1}, "bad": {"real": 1, "observed": 1},
                   "2026-12-08": {"real": "x"}, "2026-12-07": 5},
        "peak_minutes": {"2026-12-09": 5, "bad": 1, "2026-12-08": "x", "2026-12-07": math.inf},
    })
    assert len(junk.entries) == 1 and junk.peak_minutes == {"2026-12-09": 5.0}
    assert junk.counts == {"2026-12-09": {"real": 2, "observed": 1}}
    assert Adjustment.from_dict({**good, "observed": "false"}).observed is False
    for bad in (None, [], "x", {"entries": 5, "peak_minutes": []}):
        assert ActivityLog.from_dict(bad).entries == []


@pytest.mark.parametrize("data", [{"entries": [{"time": "2026-12-09T16:00:00+00:00", "zone": "z", "status": "s", "value": 1}]}])
def test_minimal_entry_is_accepted(data) -> None:
    entry = ActivityLog.from_dict(data).entries[0]
    assert entry.previous is None and entry.observed is False


def test_peak_span_splits_at_local_midnight() -> None:
    log = ActivityLog()
    log.add_peak_span(at(8, 22, 50), at(8, 23, 10), AMS)  # 23:50 -> 00:10 local
    assert log.peak_minutes == {"2026-12-08": pytest.approx(10), "2026-12-09": pytest.approx(10)}


def test_peak_span_counts_real_time_on_a_dst_day() -> None:
    log = ActivityLog()
    # 25 Oct 2026: 03:00 CEST becomes 02:00 CET, so 01:30 -> 05:00 local is 4.5 h.
    start = datetime(2026, 10, 24, 23, 30, tzinfo=UTC)
    log.add_peak_span(start, start + timedelta(hours=4, minutes=30), AMS)
    assert log.peak_minutes["2026-10-25"] == pytest.approx(270)
    assert log.days(datetime(2026, 10, 25, 12, tzinfo=UTC), AMS, count=2)[-1]["peak_minutes"] == 270
    # A whole day of peak is 25 h long on that date.
    long_day = ActivityLog()
    long_day.add_peak_span(datetime(2026, 10, 24, 22, tzinfo=UTC), datetime(2026, 10, 25, 23, tzinfo=UTC), AMS)
    assert long_day.peak_minutes["2026-10-25"] == pytest.approx(25 * 60)

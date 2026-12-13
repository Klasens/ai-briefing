"""Scheduling: X runs at fixed New York times (DST-aware), web polling on an interval."""

from datetime import UTC, datetime, timedelta
from datetime import time as clock

import pytest
from pydantic import ValidationError

from ainews.cli import build_parser, cmd_x_collect
from ainews.config import MonitoringConfig
from ainews.scheduler import DailyAt, Every, Job, missed_slot, run_pending

NY = DailyAt((clock(7), clock(19)), "America/New_York")


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (utc(2026, 10, 17, 10, 0), utc(2026, 10, 17, 11, 0)),  # 06:00 EDT -> 07:00 EDT
        (utc(2026, 10, 17, 11, 0), utc(2026, 10, 17, 23, 0)),  # exactly 07:00 -> 19:00
        (utc(2026, 10, 18, 0, 30), utc(2026, 10, 18, 11, 0)),  # 20:30 EDT -> next day 07:00
        (utc(2026, 11, 1, 10, 0), utc(2026, 11, 1, 12, 0)),  # DST ended overnight: 07:00 EST
        (utc(2026, 3, 8, 10, 0), utc(2026, 3, 8, 11, 0)),  # DST began overnight: 07:00 EDT
        (utc(2026, 12, 31, 23, 30), utc(2027, 1, 1, 0, 0)),  # 18:30 EST -> 19:00 EST, new year UTC
    ],
)
def test_daily_next_after(now, expected):
    assert NY.next_after(now) == expected


def test_daily_last_at_or_before():
    assert NY.last_at_or_before(utc(2026, 10, 17, 15, 0)) == utc(2026, 10, 17, 11, 0)
    assert NY.last_at_or_before(utc(2026, 10, 17, 10, 0)) == utc(2026, 10, 16, 23, 0)


def test_two_runs_per_day_twelve_hours_apart():
    t, runs = utc(2026, 10, 17, 0, 0), []
    for _ in range(4):
        t = NY.next_after(t)
        runs.append(t)
    assert [r.hour for r in runs] == [11, 23, 11, 23]  # 07:00 and 19:00 EDT


def test_missed_slot():
    now = utc(2026, 10, 17, 15, 0)  # 11:00 EDT; last slot was 07:00 EDT (11:00Z)
    assert missed_slot(NY, None, now) is False  # fresh install: wait for the schedule
    assert missed_slot(NY, utc(2026, 10, 16, 23, 5), now) is True  # ran at 19:05, slept past 07:00
    assert missed_slot(NY, utc(2026, 10, 17, 11, 2), now) is False  # 07:00 run happened
    assert missed_slot(Every(timedelta(minutes=5)), utc(2000, 1, 1), now) is False


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def test_run_pending_runs_daily_job_only_at_its_slots():
    clock_ = Clock(utc(2026, 10, 17, 10, 0))  # 06:00 EDT
    calls = []
    job = Job("x.collect", NY, lambda: calls.append(clock_.t))

    run_pending([job], now=clock_)
    assert calls == [] and job.next_run == utc(2026, 10, 17, 11, 0)

    clock_.t = utc(2026, 10, 17, 10, 59)
    run_pending([job], now=clock_)
    assert calls == []

    clock_.t = utc(2026, 10, 17, 11, 0, 1)
    run_pending([job], now=clock_)
    assert len(calls) == 1 and job.next_run == utc(2026, 10, 17, 23, 0)

    run_pending([job], now=clock_)  # same moment again: no second run
    assert len(calls) == 1


def test_run_at_start_and_interval_jobs_run_immediately():
    clock_ = Clock(utc(2026, 10, 17, 15, 0))
    calls = []
    daily = Job("x.collect", NY, lambda: calls.append("x"), run_at_start=True)
    web = Job("web.collect", Every(timedelta(minutes=5)), lambda: calls.append("web"))
    run_pending([daily, web], now=clock_)
    assert calls == ["x", "web"]
    assert daily.next_run == utc(2026, 10, 17, 23, 0)
    assert web.next_run == utc(2026, 10, 17, 15, 5)


def test_failing_job_is_rescheduled():
    clock_ = Clock(utc(2026, 10, 17, 11, 0))
    job = Job("x.collect", NY, lambda: 1 / 0, run_at_start=True)
    run_pending([job], now=clock_)
    assert job.next_run == utc(2026, 10, 17, 23, 0)


def _with_x(small_config, **x) -> dict:
    data = small_config.model_dump(mode="json")
    data["x"].update(x)
    return data


def test_shipped_schedule(shipped_config):
    assert shipped_config.x.schedule.timezone == "America/New_York"
    assert [t.strftime("%H:%M") for t in shipped_config.x.schedule.times] == ["07:00"]
    assert shipped_config.x.lookback == timedelta(hours=25)
    assert shipped_config.web.poll_interval == timedelta(minutes=5)


def test_unquoted_yaml_time_is_rejected(small_config):
    data = _with_x(small_config, schedule={"times": [420, 1140]})  # what YAML makes of 07:00
    with pytest.raises(ValidationError, match="quote"):
        MonitoringConfig.model_validate(data)


@pytest.mark.parametrize(
    "schedule",
    [
        {"times": ["07:00"], "timezone": "Mars/Olympus"},
        {"times": ["07:00", "07:00"]},
        {"times": []},
    ],
)
def test_invalid_schedules(small_config, schedule):
    with pytest.raises(ValidationError):
        MonitoringConfig.model_validate(_with_x(small_config, schedule=schedule))


def test_lookback_must_cover_the_gap_between_runs(small_config):
    once_a_day = {"times": ["07:00"]}  # 24h gap, 25h across a DST change
    with pytest.raises(ValidationError, match="longest gap"):
        MonitoringConfig.model_validate(_with_x(small_config, schedule=once_a_day))
    ok = MonitoringConfig.model_validate(_with_x(small_config, schedule=once_a_day, lookback="25h"))
    assert ok.x.lookback == timedelta(hours=25)


def test_removed_poll_interval_key_is_an_error(small_config):
    with pytest.raises(ValidationError, match="poll_interval"):
        MonitoringConfig.model_validate(_with_x(small_config, poll_interval="30m"))


def test_manual_trigger_still_exists():
    args = build_parser().parse_args(["x", "collect"])
    assert args.fn is cmd_x_collect

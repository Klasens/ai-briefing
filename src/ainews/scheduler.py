"""A deliberately small scheduler: run each job on its schedule, forever.

changedetection.io does its own site-check scheduling; this only paces our polling of it and of
X. One process, one thread, no overlap between jobs. Two kinds of schedule:

- `Every(interval)`: runs at start, then `interval` after each run finishes (website polling).
- `DailyAt(times, timezone)`: runs at wall-clock times in a timezone, DST-aware (X collection).
  A slot missed because the worker was down runs once when it comes back (see `missed_slot`).

Times are tracked in UTC wall-clock, not monotonic time, so a daily slot means the same thing
across restarts.
"""

from __future__ import annotations

import logging
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import time as clock
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from ainews.store import Store

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Every:
    interval: timedelta

    def next_after(self, t: datetime) -> datetime:
        return t + self.interval

    def describe(self) -> str:
        return f"every {self.interval}"


@dataclass(frozen=True)
class DailyAt:
    times: tuple[clock, ...]
    timezone: str

    def __post_init__(self) -> None:
        if not self.times:
            raise ValueError("DailyAt needs at least one time")

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def _slots_around(self, t: datetime) -> list[datetime]:
        """Every slot from the day before t's local date to the day after, in UTC, sorted."""
        local_day = t.astimezone(self.tz).date()
        slots = [
            datetime.combine(local_day + timedelta(days=d), tm, tzinfo=self.tz).astimezone(UTC)
            for d in (-1, 0, 1)
            for tm in self.times
        ]
        return sorted(slots)

    def next_after(self, t: datetime) -> datetime:
        return next(s for s in self._slots_around(t) if s > t)

    def last_at_or_before(self, t: datetime) -> datetime:
        return [s for s in self._slots_around(t) if s <= t][-1]

    def describe(self) -> str:
        return f"daily at {', '.join(tm.strftime('%H:%M') for tm in self.times)} {self.timezone}"


Schedule = Every | DailyAt


def missed_slot(schedule: Schedule, last_run: datetime | None, now: datetime) -> bool:
    """True when a DailyAt slot passed since the last recorded run (the worker was down for it).

    With no recorded run at all (a fresh install) nothing counts as missed; the first run is the
    next slot, or a manual `ainews x collect`.
    """
    if not isinstance(schedule, DailyAt) or last_run is None:
        return False
    return last_run < schedule.last_at_or_before(now)


@dataclass
class Job:
    name: str
    schedule: Schedule
    fn: Callable[[], object]
    run_at_start: bool = False
    next_run: datetime | None = field(default=None)


def first_run(job: Job, now: datetime) -> datetime:
    if job.run_at_start or isinstance(job.schedule, Every):
        return now
    return job.schedule.next_after(now)


def run_pending(
    jobs: list[Job], now: Callable[[], datetime] = utcnow, store: Store | None = None
) -> None:
    """Run every job that is due, then schedule its next run from the time it finished.

    With a store, each run leaves cursors: `job:<name>:ok_at` or `job:<name>:failed_at` (the time
    the run started) and, on failure, `job:<name>:error` (the first line of the exception). A
    success leaves the error in place; `ok_at` newer than `failed_at` means the job recovered.
    """
    for job in jobs:
        if job.next_run is None:
            job.next_run = first_run(job, now())
        if now() < job.next_run:
            continue
        started_at = now().isoformat()
        started = time.monotonic()
        try:
            result = job.fn()
            log.info("%s finished in %.1fs: %s", job.name, time.monotonic() - started, result)
            if store is not None:
                store.set_cursor(f"job:{job.name}:ok_at", started_at)
        except Exception as exc:
            log.exception("%s failed; will retry at its next scheduled run", job.name)
            if store is not None:
                store.set_cursor(f"job:{job.name}:failed_at", started_at)
                store.set_cursor(f"job:{job.name}:error", (str(exc).splitlines() or [""])[0][:200])
        job.next_run = job.schedule.next_after(now())
        log.info("%s next run at %s", job.name, job.next_run.isoformat(timespec="minutes"))


def run_forever(jobs: list[Job], tick: float = 1.0, store: Store | None = None) -> None:
    stopping = False

    def stop(signum, _frame):
        nonlocal stopping
        log.info("signal %s received; stopping after the current job", signum)
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    now = utcnow()
    for job in jobs:
        job.next_run = job.next_run or first_run(job, now)  # a job may come with its first run
        log.info(
            "scheduled %s %s; first run at %s",
            job.name,
            job.schedule.describe(),
            job.next_run.isoformat(timespec="minutes"),
        )

    while not stopping:
        run_pending(jobs, store=store)
        time.sleep(tick)

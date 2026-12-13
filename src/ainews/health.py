"""What is wrong right now, in plain sentences, read from the cursors the worker leaves.

`check` only reads, so the reader can call it on its read-only store. A problem is something
that went wrong and needs a look; a note is something switched off on purpose (a missing key).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ainews.config import MonitoringConfig
from ainews.notify import LAST_SENT_CURSOR
from ainews.settings import Settings
from ainews.sources.yc.feeds import in_batches
from ainews.store import Store

GRACE = timedelta(minutes=30)  # how long after the digest slot its digest and push may take


@dataclass
class Health:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def when(value: str, tz: ZoneInfo, now: datetime) -> str:
    """A stored UTC time as local wall-clock time: "Wed 08:00", with the date if over 6 days."""
    t = datetime.fromisoformat(value).astimezone(tz)
    if now - t > timedelta(days=6):
        return f"{t:%Y-%m-%d %H:%M}"
    return f"{t:%a %H:%M}"


def _reason(error: str | None) -> str:
    return f": {error}" if error else " (no message)"


def job_failures(store: Store, tz: ZoneInfo, now: datetime) -> list[str]:
    out = []
    for name, failed_at in store.cursors("job:").items():
        if not name.endswith(":failed_at"):
            continue
        job = name.removeprefix("job:").removesuffix(":failed_at")
        ok_at = store.get_cursor(f"job:{job}:ok_at")
        if ok_at and datetime.fromisoformat(ok_at) >= datetime.fromisoformat(failed_at):
            continue
        error = store.get_cursor(f"job:{job}:error")
        out.append(f"{job} failed at {when(failed_at, tz, now)}{_reason(error)}")
    return out


def feed_failures(store: Store, cfg: MonitoringConfig, tz: ZoneInfo, now: datetime) -> list[str]:
    if not cfg.rss.enabled:
        return []
    out = []
    for f in cfg.rss.feeds:
        since = store.get_cursor(f"rss:{f.id}:failing_since")
        if since:
            error = store.get_cursor(f"rss:{f.id}:error")
            out.append(f"feed {f.name} failing since {when(since, tz, now)}{_reason(error)}")
    return out


def digest_problems(
    store: Store, cfg: MonitoringConfig, settings: Settings, now: datetime
) -> list[str]:
    out = [] if settings.ntfy_enabled else ["push not configured (NTFY_URL and NTFY_TOPIC)"]
    if not cfg.digest.enabled:
        return out
    tz = ZoneInfo(cfg.digest.timezone)
    today = now.astimezone(tz).date()
    slot = datetime.combine(today, cfg.digest.time, tzinfo=tz)
    if now < slot + GRACE:
        return out
    day = today.isoformat()
    if store.get_digest(day) is None:
        out.append(f"no digest for {day} (due at {cfg.digest.time:%H:%M})")
    elif settings.ntfy_enabled:
        last = store.get_cursor(LAST_SENT_CURSOR)
        if last is None or last < day:
            out.append(f"push for {day} not sent")
    return out


def brief_problems(
    store: Store, cfg: MonitoringConfig, settings: Settings, now: datetime
) -> list[str]:
    """Today's brief: failed, or missing once its slot is `GRACE` past. Nothing without a key."""
    if not cfg.brief.enabled or not settings.deepseek_enabled:
        return []
    tz = ZoneInfo(cfg.brief.timezone)
    today = now.astimezone(tz).date()
    day = today.isoformat()
    row = store.get_brief(day)
    if row is None:
        if now >= datetime.combine(today, cfg.brief.time, tzinfo=tz) + GRACE:
            return [f"no brief for {day} (due at {cfg.brief.time:%H:%M})"]
        return []
    if row["payload"] is None:
        return [f"brief for {day} failed{_reason(row['error'])}"]
    return []


def yc_note(store: Store, cfg: MonitoringConfig) -> str:
    companies = [c for c in store.yc_companies() if in_batches(cfg, c)]
    with_feed = sum(1 for c in companies if c.get("feed_url"))
    return f"YC: {len(companies)} companies, {with_feed} with a feed"


def check(store: Store, cfg: MonitoringConfig, settings: Settings, now: datetime) -> Health:
    tz = ZoneInfo(cfg.digest.timezone)
    h = Health()
    h.problems += job_failures(store, tz, now)
    h.problems += feed_failures(store, cfg, tz, now)
    h.problems += digest_problems(store, cfg, settings, now)
    h.problems += brief_problems(store, cfg, settings, now)
    if cfg.x.enabled and not settings.x_enabled:
        h.notes.append("X is off: no X_BEARER_TOKEN")
    if cfg.web.enabled and not settings.changedetection_enabled:
        h.notes.append("page watches are off: no CHANGEDETECTION_API_KEY")
    if cfg.brief.enabled and not settings.deepseek_enabled:
        h.notes.append("brief is off: no DEEPSEEK_API_KEY")
    if cfg.papers.enabled and cfg.papers.explain and not settings.deepseek_enabled:
        h.notes.append("paper explanations are off: no DEEPSEEK_API_KEY")
    if cfg.yc.enabled:
        h.notes.append(yc_note(store, cfg))
    return h


def last_successes(store: Store, tz: ZoneInfo, now: datetime) -> dict[str, str]:
    """Each job's last success as local time, by job name."""
    return {
        name.removeprefix("job:").removesuffix(":ok_at"): when(value, tz, now)
        for name, value in store.cursors("job:").items()
        if name.endswith(":ok_at")
    }

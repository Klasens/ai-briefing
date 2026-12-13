"""Monitoring config: what to watch and how often. Loaded from YAML (config/monitoring.yaml)."""

from __future__ import annotations

import re
from datetime import time, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from ainews.urls import canonical_url

_DURATION = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_duration(value: str | int | timedelta) -> timedelta:
    """'30m', '6h', '1d', '2w', or a number of seconds."""
    if isinstance(value, timedelta):
        return value
    if isinstance(value, int):
        return timedelta(seconds=value)
    match = _DURATION.match(value)
    if not match:
        try:  # ISO 8601 (PT30M), which is how pydantic serializes a timedelta
            return TypeAdapter(timedelta).validate_python(value)
        except ValidationError:
            raise ValueError(f"invalid duration {value!r}; use e.g. 30m, 6h, 1d") from None
    return timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})


Duration = Annotated[timedelta, BeforeValidator(parse_duration)]


class Strict(BaseModel):
    """Unknown keys are errors, so a typo or a renamed setting cannot be silently ignored."""

    model_config = ConfigDict(extra="forbid")


Category = Literal[
    "announcements",
    "product",
    "docs",
    "pricing",
    "policy",
    "research",
    "status",
    "news",
    "analysis",
    "community",
    "yc",
]


class Page(Strict):
    url: str
    category: Category
    title: str | None = None
    interval: Duration | None = None
    # changedetection fetcher: plain HTTP is cheap; use "html_webdriver" for JS-rendered pages
    # (needs the browser profile in docker-compose).
    fetch_backend: Literal["system", "html_requests", "html_webdriver"] = "system"
    # Optional CSS/XPath selectors to restrict what counts as a change (e.g. the article list).
    include_filters: list[str] = Field(default_factory=list)


class Company(Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    keywords: list[str] = Field(default_factory=list)
    x_handles: list[str] = Field(default_factory=list)
    pages: list[Page] = Field(default_factory=list)

    @field_validator("x_handles")
    @classmethod
    def _strip_at(cls, handles: list[str]) -> list[str]:
        return [h.lstrip("@") for h in handles]


class Thresholds(Strict):
    """Engagement floors. Pushed into the X query as min_likes:/min_reposts:/min_replies:, so
    X only returns (and bills for) posts above them, and re-checked locally."""

    min_likes: int = 0
    min_reposts: int = 0
    min_replies: int = 0
    # all: every floor must be met. any: crossing one floor is enough.
    match: Literal["all", "any"] = "any"

    @model_validator(mode="after")
    def _at_least_one(self) -> Thresholds:
        if not (self.min_likes or self.min_reposts or self.min_replies):
            raise ValueError("set at least one of min_likes, min_reposts, min_replies")
        return self

    def operators(self) -> list[str]:
        ops = []
        if self.min_likes:
            ops.append(f"min_likes:{self.min_likes}")
        if self.min_reposts:
            ops.append(f"min_reposts:{self.min_reposts}")
        if self.min_replies:
            ops.append(f"min_replies:{self.min_replies}")
        return ops

    def passes(self, metrics: dict[str, int]) -> bool:
        checks = []
        if self.min_likes:
            checks.append(metrics.get("like_count", 0) >= self.min_likes)
        if self.min_reposts:
            checks.append(metrics.get("retweet_count", 0) >= self.min_reposts)
        if self.min_replies:
            checks.append(metrics.get("reply_count", 0) >= self.min_replies)
        return all(checks) if self.match == "all" else any(checks)


class Topic(Strict):
    """A named X search. `terms` are OR-ed together; `query` is a raw X query used as is."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    terms: list[str] = Field(default_factory=list)
    query: str | None = None
    thresholds: Thresholds | None = None

    @model_validator(mode="after")
    def _terms_or_query(self) -> Topic:
        if bool(self.terms) == bool(self.query):
            raise ValueError(f"topic {self.name}: set exactly one of terms or query")
        return self


class WebConfig(Strict):
    enabled: bool = True
    # How often we poll changedetection for new snapshots (not how often it checks sites).
    poll_interval: Duration = timedelta(minutes=5)
    # Default site check interval for pages without their own.
    check_interval: Duration = timedelta(hours=1)
    # Tag every watch this repo manages, so sync never touches watches added by hand.
    managed_tag: str = "ainews"
    # Max characters of diff text kept on an event.
    max_diff_chars: int = 4000


class XSchedule(Strict):
    """Wall-clock times the X collector runs, in `timezone` (DST-aware)."""

    times: list[time] = Field(default_factory=lambda: [time(7), time(19)], min_length=1)
    timezone: str = "America/New_York"

    @field_validator("times", mode="before")
    @classmethod
    def _quoted(cls, times: object) -> object:
        # YAML 1.1 reads an unquoted 07:00 as the base-60 integer 420.
        if isinstance(times, list) and any(isinstance(t, int) for t in times):
            raise ValueError('quote schedule times in YAML, e.g. ["07:00", "19:00"]')
        return times

    @field_validator("times")
    @classmethod
    def _sorted_unique(cls, times: list[time]) -> list[time]:
        if len(set(times)) != len(times):
            raise ValueError("schedule times must be unique")
        if any(t.second or t.microsecond or t.tzinfo for t in times):
            raise ValueError("schedule times are HH:MM, without seconds or offsets")
        return sorted(times)

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown timezone {value!r}; use an IANA name") from None
        return value

    def longest_gap(self) -> timedelta:
        """Longest wall-clock gap between consecutive runs, plus an hour for a DST change."""
        minutes = [t.hour * 60 + t.minute for t in self.times]
        gaps = [b - a for a, b in zip(minutes, minutes[1:], strict=False)]
        gaps.append(24 * 60 - minutes[-1] + minutes[0])
        return timedelta(minutes=max(gaps)) + timedelta(hours=1)


class XConfig(Strict):
    enabled: bool = True
    schedule: XSchedule = XSchedule()
    # How far back each search looks. Recent search only covers the last 7 days.
    lookback: Duration = timedelta(hours=24)
    thresholds: Thresholds
    # Appended to every query. -is:retweet avoids billing for reposts of the same post.
    base_filters: str = "-is:retweet lang:en"
    # Build one search per company from its keywords and handles.
    company_queries: bool = True
    topics: list[Topic] = Field(default_factory=list)
    # 512 on self-serve/pay-per-use recent search, 4096 on Enterprise.
    max_query_length: int = 512
    # Cost guards. Each returned post is billed (deduplicated per UTC day). The budget is per
    # UTC calendar month, which may not line up with X's own billing cycle.
    max_posts_per_query: int = Field(100, ge=10, le=1000)
    monthly_post_budget: int = Field(5000, ge=0)

    @field_validator("lookback")
    @classmethod
    def _within_recent_window(cls, value: timedelta) -> timedelta:
        if value > timedelta(days=7) - timedelta(minutes=1):
            raise ValueError("lookback must be under 7 days (recent search window)")
        return value

    @model_validator(mode="after")
    def _schedule_within_lookback(self) -> XConfig:
        gap = self.schedule.longest_gap()
        if gap > self.lookback:
            raise ValueError(
                f"lookback ({self.lookback}) must cover the longest gap between scheduled runs "
                f"({gap}, including a DST hour), or posts fall between runs"
            )
        return self


class Feed(Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    url: str
    company: str | None = None  # a companies[].id
    category: Category
    priority: int = Field(2, ge=1, le=3)  # 1 is always shown first
    interval: Duration | None = None
    # If set, an entry is kept only when its title or summary contains one (case-insensitive,
    # whole word).
    require_keywords: list[str] = Field(default_factory=list)


class RssConfig(Strict):
    enabled: bool = True
    default_interval: Duration = timedelta(hours=1)
    # The first fetch of a feed keeps only entries dated within this window.
    backfill: Duration = timedelta(days=3)
    user_agent: str = "ainews/0.1 (+personal reader)"
    feeds: list[Feed] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_feeds(self) -> RssConfig:
        ids = [f.id for f in self.feeds]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate feed ids: {sorted(dupes)}")
        return self


class YcConfig(Strict):
    """The recent YC batches: the company list, refreshed from the batch API, and how often each
    company is swept."""

    enabled: bool = False
    # Each batch is fetched from `<api>/<batch>.json`.
    api: str = "https://yc-oss.github.io/api/batches"
    batches: list[str] = Field(default_factory=list)  # e.g. fall-2026
    refresh_interval: Duration = timedelta(days=7)
    # How often a company without a feed has its homepage checked.
    homepage_interval: Duration = timedelta(days=1)
    # How long before a company with no feed found is looked at again.
    feed_recheck: Duration = timedelta(days=7)
    # Tag on every homepage watch the YC sweep manages.
    managed_tag: str = "ainews-yc"


class PapersConfig(Strict):
    """Hugging Face Daily Papers: each day's list, fetched as `<api>?date=<day>`, each paper
    stored on the day it was listed."""

    enabled: bool = False
    api: str = "https://huggingface.co/api/daily_papers"
    interval: Duration = timedelta(hours=3)
    # The most papers shown per day.
    show: int = Field(15, ge=0)
    # Each paper's plain-English explanation, written by DeepSeek from its abstract.
    explain: bool = False
    explain_model: str = "deepseek-flash"
    explain_api: str = "https://api.deepseek.com/chat/completions"


Clock = time  # `DigestConfig.time` would shadow the type inside that class


class SectionCaps(Strict):
    """Most items each digest section shows; the rest are counted as dropped."""

    announcements: int = Field(15, ge=0)
    changes: int = Field(10, ge=0)
    news: int = Field(10, ge=0)
    analysis: int = Field(6, ge=0)
    community: int = Field(6, ge=0)
    x: int = Field(8, ge=0)


class DigestConfig(Strict):
    """The morning digest: built once a day at `time` in `timezone`, from what was seen since
    the previous one."""

    enabled: bool = True
    time: Clock = Clock(7, 15)
    timezone: str = "America/New_York"
    max_items: int = Field(40, ge=0)
    section_caps: SectionCaps = SectionCaps()

    @field_validator("time", mode="before")
    @classmethod
    def _quoted(cls, value: object) -> object:
        if isinstance(value, int):
            raise ValueError('quote the digest time in YAML, e.g. "07:15"')
        return value

    @field_validator("time")
    @classmethod
    def _plain(cls, value: Clock) -> Clock:
        if value.second or value.microsecond or value.tzinfo:
            raise ValueError("the digest time is HH:MM, without seconds or offsets")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        return XSchedule._known_zone(value)


class BriefConfig(Strict):
    """The brief DeepSeek writes: built once a day at `time` in `timezone`, from the same day's
    window as the digest, and shown as the reader's home page."""

    enabled: bool = False
    model: str = "deepseek-flash"
    api: str = "https://api.deepseek.com/chat/completions"
    time: Clock = Clock(7, 25)
    timezone: str = "America/New_York"
    effort: Literal["low", "high", "max"] = "high"  # DeepSeek's reasoning_effort
    # Most items sent to the model in one brief.
    max_items: int = Field(250, ge=0)
    # What the reader cares about, in plain words; goes into the prompt.
    interests: str = ""
    # The reader's first name, if the brief should address them by it; goes into the prompt.
    reader: str = ""

    @field_validator("time", mode="before")
    @classmethod
    def _quoted(cls, value: object) -> object:
        if isinstance(value, int):
            raise ValueError('quote the brief time in YAML, e.g. "07:25"')
        return value

    @field_validator("time")
    @classmethod
    def _plain(cls, value: Clock) -> Clock:
        if value.second or value.microsecond or value.tzinfo:
            raise ValueError("the brief time is HH:MM, without seconds or offsets")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        return XSchedule._known_zone(value)


class MonitoringConfig(Strict):
    companies: list[Company] = Field(default_factory=list)
    web: WebConfig = WebConfig()
    x: XConfig
    rss: RssConfig = RssConfig()
    digest: DigestConfig = DigestConfig()
    brief: BriefConfig = BriefConfig()
    yc: YcConfig = YcConfig()
    papers: PapersConfig = PapersConfig()

    @model_validator(mode="after")
    def _unique_ids(self) -> MonitoringConfig:
        ids = [c.id for c in self.companies]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate company ids: {sorted(dupes)}")
        urls = [p.url for c in self.companies for p in c.pages]
        dupe_urls = {u for u in urls if urls.count(u) > 1}
        if dupe_urls:
            raise ValueError(f"duplicate page urls: {sorted(dupe_urls)}")
        names = [t.name for t in self.x.topics] + [c.id for c in self.companies]
        dupe_names = {n for n in names if names.count(n) > 1}
        if dupe_names:
            raise ValueError(f"duplicate topic/company names: {dupe_names}")
        company_ids = {c.id for c in self.companies}
        pages = {canonical_url(p.url) for c in self.companies for p in c.pages}
        for feed in self.rss.feeds:
            if feed.company and feed.company not in company_ids:
                raise ValueError(f"feed {feed.id}: unknown company {feed.company!r}")
            if canonical_url(feed.url) in pages:
                raise ValueError(
                    f"feed {feed.id}: {feed.url} is also a watched page; keep one of the two"
                )
        return self

    def page_index(self) -> dict[str, tuple[Company, Page]]:
        return {p.url: (c, p) for c in self.companies for p in c.pages}


def load_config(path: Path) -> MonitoringConfig:
    with path.open() as f:
        return MonitoringConfig.model_validate(yaml.safe_load(f) or {})

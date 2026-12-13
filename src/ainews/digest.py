"""The morning digest: what was seen since the last one, one item per story, in a fixed order.

The window runs on `first_seen_at` (when we saw an event), not on when it was published, so an
article that turns up late in its feed still lands in the next digest. Events with the same
canonical link form one item; its lead is the most important of them and the rest are `also`.
The same store and date always give the same digest, so building a date again just replaces it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from ainews.config import MonitoringConfig
from ainews.events import Event, EventKind, utcnow
from ainews.store import Store

SECTIONS = ("announcements", "changes", "news", "analysis", "community", "x")
LAST_RUN_CURSOR = "digest:last_run"


@dataclass
class Item:
    lead: Event
    also: list[Event] = field(default_factory=list)


@dataclass
class Section:
    name: str
    items: list[Item] = field(default_factory=list)


@dataclass
class Digest:
    date: date
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    sections: list[Section]
    dropped: int = 0


def priority(e: Event) -> int:
    """`priority:<n>` from the event's tags; X posts and page changes count as 1."""
    if e.kind != EventKind.ARTICLE:
        return 1
    for tag in e.tags:
        if tag.startswith("priority:") and tag[9:].isdigit():
            return int(tag[9:])
    return 2  # a feed's default priority


def engagement(e: Event) -> int:
    """HN points, or X likes plus twice the reposts."""
    m = e.metrics
    if "points" in m:
        return m["points"]
    return m.get("like_count", 0) + 2 * m.get("retweet_count", 0)


def section_of(e: Event) -> str:
    if e.kind == EventKind.PAGE_CHANGED:
        return "changes"
    if e.kind == EventKind.VIRAL_POST:
        return "x"
    cats = set(e.categories)
    if "announcements" in cats and priority(e) <= 2:
        return "announcements"
    for name in ("news", "analysis", "community"):
        if name in cats:
            return name
    return "news"  # a priority-3 company post, or a feed with another category


def window_end(cfg: MonitoringConfig, day: date) -> datetime:
    tz = ZoneInfo(cfg.digest.timezone)
    return datetime.combine(day, cfg.digest.time, tzinfo=tz).astimezone(UTC)


def _lead_key(e: Event) -> tuple:
    return (priority(e), e.occurred_at, e.id)


def _order_key(item: Item) -> tuple:
    e = item.lead
    return (priority(e), -engagement(e), -e.occurred_at.timestamp(), e.id)


def build_digest(store: Store, cfg: MonitoringConfig, date: date) -> Digest:
    """Build the digest for local date `date` and store it, replacing any earlier build."""
    end = window_end(cfg, date)
    previous = store.digest_before(date.isoformat())
    start = previous["window_end"] if previous else end - timedelta(hours=24)

    groups: dict[str, list[Event]] = {}
    for e in store.seen_between(start, end):
        if "yc" in e.categories:
            continue  # YC items appear only in the YC tab
        if e.kind == EventKind.PAPER or (
            e.kind == EventKind.ARTICLE and "research" in e.categories
        ):
            continue  # papers and the labs' research posts appear only in the Research tab
        groups.setdefault(e.canonical_url, []).append(e)

    by_section: dict[str, list[Item]] = {name: [] for name in SECTIONS}
    for events in groups.values():
        events.sort(key=_lead_key)
        item = Item(lead=events[0], also=events[1:])
        by_section[section_of(item.lead)].append(item)

    caps = cfg.digest.section_caps
    room, dropped, sections = cfg.digest.max_items, 0, []
    for name in SECTIONS:
        items = sorted(by_section[name], key=_order_key)
        keep = min(getattr(caps, name), room, len(items))
        dropped += len(items) - keep
        room -= keep
        sections.append(Section(name, items[:keep]))

    digest = Digest(date, utcnow(), start, end, sections, dropped)
    store.save_digest(
        date.isoformat(),
        digest.generated_at,
        start,
        end,
        {s.name: [[i.lead.id] + [a.id for a in i.also] for i in s.items] for s in sections},
        dropped,
    )
    return digest


def load_digest(store: Store, day: date | None = None) -> Digest | None:
    """A stored digest (the latest when `day` is None), its events read back from the store."""
    row = store.get_digest(day.isoformat() if day else None)
    if row is None:
        return None
    ids = [i for groups in row["items"].values() for g in groups for i in g]
    events = store.get_many(ids)
    sections = []
    for name in SECTIONS:
        items = []
        for g in row["items"].get(name, []):
            found = [events[i] for i in g if i in events]
            if found and found[0].id == g[0]:
                items.append(Item(lead=found[0], also=found[1:]))
        sections.append(Section(name, items))
    return Digest(
        date.fromisoformat(row["date"]),
        row["generated_at"],
        row["window_start"],
        row["window_end"],
        sections,
        row["dropped"],
    )


def source_label(e: Event, cfg: MonitoringConfig) -> str:
    """The feed's name for an article, the author for an X post, else the source."""
    feeds = {f.id: f.name for f in cfg.rss.feeds}
    for tag in e.tags:
        if tag.startswith("feed:"):
            return feeds.get(tag[5:], tag[5:])
    if e.kind == EventKind.VIRAL_POST and e.author:
        return f"X @{e.author}"
    return e.source.value


def engagement_label(e: Event) -> str:
    if "points" in e.metrics:
        return f"{e.metrics['points']} points"
    if "like_count" in e.metrics:
        return f"{e.metrics['like_count']} likes"
    return ""


def _plain(s: str) -> str:
    """Lower case, no punctuation or spaces: for comparing a text with its title."""
    return re.sub(r"[\W_]", "", s.lower())


def excerpt(e: Event, limit: int = 280) -> str:
    """The publisher's own summary of an article, cut to `limit`; "" when it only repeats the title.

    A long text is cut at the last sentence end inside the limit when that keeps at least half of
    it, otherwise at the last space, and ends with "…".
    """
    if e.kind != EventKind.ARTICLE:
        return ""
    text = " ".join(e.text.split())
    title = _plain(e.title)
    if not text or (title and _plain(text).startswith(title)):
        return ""
    if len(text) <= limit:
        return text
    window = text[: limit + 1]  # one more, so a sentence ending right at the limit is seen
    end = max(window.rfind(p) for p in (". ", "! ", "? "))
    if end + 1 >= limit / 2:
        return text[: end + 1] + "…"
    space = text[:limit].rfind(" ")
    return (text[:space] if space > 0 else text[: limit - 1]).rstrip() + "…"


def render_text(d: Digest, cfg: MonitoringConfig) -> str:
    tz = ZoneInfo(cfg.digest.timezone)
    count = sum(len(s.items) for s in d.sections)
    lines = [
        f"ainews digest {d.date.isoformat()}: {count} items, {d.dropped} dropped",
        f"seen {d.window_start.astimezone(tz):%Y-%m-%d %H:%M}"
        f" to {d.window_end.astimezone(tz):%Y-%m-%d %H:%M} {cfg.digest.timezone}",
    ]
    for s in d.sections:
        if not s.items:
            continue
        lines += ["", f"== {s.name} =="]
        for item in s.items:
            e = item.lead
            meta = [source_label(e, cfg), f"{e.occurred_at.astimezone(tz):%m-%d %H:%M}"]
            meta += [m for m in [engagement_label(e)] if m]
            lines.append(f"- {e.title}")
            lines.append(f"  {e.url}")
            lines.append(f"  {' · '.join(meta)}")
            if summary := excerpt(e):
                lines.append(f"  {summary}")
            if item.also:
                also = [
                    " ".join(filter(None, [source_label(a, cfg), engagement_label(a)]))
                    for a in item.also
                ]
                lines.append(f"  also: {', '.join(also)}")
    if count == 0:
        lines += ["", "nothing new in this window"]
    return "\n".join(lines)

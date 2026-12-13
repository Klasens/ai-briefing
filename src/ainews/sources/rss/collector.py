"""Read RSS and Atom feeds and store each new entry once, as an `article` event.

Polite by construction: a feed is fetched only when its interval has passed, with a conditional
GET (ETag / Last-Modified), so an unchanged feed costs one 304. One bad feed records an error and
the run moves on.

Cursors, per feed id: `rss:<id>:fetched_at` (last successful fetch, a 304 included),
`rss:<id>:failed_at` (last failed fetch, so a broken feed waits its interval too), `rss:<id>:etag`,
`rss:<id>:modified`, and `rss:<id>:floor` (the oldest date the first fetch kept; entries dated
before it were seen then and declined, so they stay out). While a feed is failing it also has
`rss:<id>:error` (the last failure's message) and `rss:<id>:failing_since` (the first failure in
the current run of failures); a successful fetch, a 304 included, deletes both.
"""

from __future__ import annotations

import io
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import feedparser
import httpx

from ainews.config import Feed, MonitoringConfig
from ainews.events import Event, EventKind, Source
from ainews.store import Store
from ainews.urls import canonical_url

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = 2000
_POINTS = re.compile(r"Points:\s*(\d+)")
_COMMENTS = re.compile(r"#\s*Comments:\s*(\d+)")
_COMMENTS_URL = re.compile(r"Comments URL:\s*(\S+?)(?:<|\s|$)")


@dataclass
class CollectResult:
    new: int = 0
    seen: int = 0
    not_modified: int = 0
    errors: dict[str, str] = field(default_factory=dict)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def strip_html(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _words(words: list[str]) -> re.Pattern[str] | None:
    if not words:
        return None
    alternatives = "|".join(re.escape(w) for w in words)
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)


def _when(entry: Any, key: str) -> datetime | None:
    parsed = entry.get(f"{key}_parsed")  # feedparser normalizes these to UTC
    return datetime(*parsed[:6], tzinfo=UTC) if parsed else None


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple) and not isinstance(value, time.struct_time):
        return [_json_safe(v) for v in value]
    if isinstance(value, time.struct_time):
        return datetime(*value[:6], tzinfo=UTC).isoformat()
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)


class RssCollector:
    def __init__(self, store: Store, cfg: MonitoringConfig, client: httpx.Client | None = None):
        self.store = store
        self.cfg = cfg
        self.client = client or httpx.Client(
            headers={"User-Agent": cfg.rss.user_agent}, timeout=20.0, follow_redirects=True
        )
        self.company_words = {c.id: _words(c.keywords) for c in cfg.companies}

    def collect(
        self, now: datetime, force: bool = False, feeds: list[str] | None = None
    ) -> CollectResult:
        result = CollectResult()
        selected = [f for f in self.cfg.rss.feeds if feeds is None or f.id in feeds]
        for feed in selected:
            if not force and not self._due(feed, now):
                continue
            try:
                self._collect_feed(feed, now, result)
            except (httpx.HTTPError, ValueError) as ex:
                first_line = (str(ex).splitlines() or [""])[0]
                message = f"{type(ex).__name__}: {first_line}"[:200]
                result.errors[feed.id] = message
                self.store.set_cursor(f"rss:{feed.id}:failed_at", now.isoformat())
                self.store.set_cursor(f"rss:{feed.id}:error", message)
                if self.store.get_cursor(f"rss:{feed.id}:failing_since") is None:
                    self.store.set_cursor(f"rss:{feed.id}:failing_since", now.isoformat())
                log.warning("rss feed %s failed: %s", feed.id, message)
        return result

    def _due(self, feed: Feed, now: datetime) -> bool:
        interval = feed.interval or self.cfg.rss.default_interval
        for name in ("fetched_at", "failed_at"):
            last = self.store.get_cursor(f"rss:{feed.id}:{name}")
            if last and now - datetime.fromisoformat(last) < interval:
                return False
        return True

    def _collect_feed(self, feed: Feed, now: datetime, result: CollectResult) -> None:
        prefix = f"rss:{feed.id}"
        headers = {"User-Agent": self.cfg.rss.user_agent}
        if etag := self.store.get_cursor(f"{prefix}:etag"):
            headers["If-None-Match"] = etag
        if modified := self.store.get_cursor(f"{prefix}:modified"):
            headers["If-Modified-Since"] = modified
        response = self.client.get(feed.url, headers=headers)
        if response.status_code == 304:
            result.not_modified += 1
            self._fetched(prefix, now)
            return
        response.raise_for_status()
        parsed = feedparser.parse(io.BytesIO(response.content))
        if parsed.bozo and not parsed.entries:
            raise ValueError(f"unparsable feed: {parsed.get('bozo_exception', 'no entries')}")
        if not parsed.version and not parsed.entries:  # e.g. a well-formed HTML error page
            raise ValueError("not a feed: no RSS or Atom found")

        floor_cursor = self.store.get_cursor(f"{prefix}:floor")
        if floor_cursor is None:  # first successful fetch: keep only the backfill window
            floor_cursor = (now - self.cfg.rss.backfill).isoformat()
            self.store.set_cursor(f"{prefix}:floor", floor_cursor)
        floor = datetime.fromisoformat(floor_cursor)

        required = _words(feed.require_keywords)
        for entry in parsed.entries:
            event = self._event(feed, entry, now)
            if event is None:
                continue
            dated = _when(entry, "published") or _when(entry, "updated")
            if dated and dated < floor:
                continue
            full_text = strip_html(entry.get("summary") or "")  # event.text is truncated
            if required and not required.search(f"{event.title} {full_text}"):
                continue
            if self.store.save(event).new:
                result.new += 1
            else:
                result.seen += 1

        if etag := response.headers.get("ETag"):
            self.store.set_cursor(f"{prefix}:etag", etag)
        if modified := response.headers.get("Last-Modified"):
            self.store.set_cursor(f"{prefix}:modified", modified)
        self._fetched(prefix, now)

    def _fetched(self, prefix: str, now: datetime) -> None:
        self.store.set_cursor(f"{prefix}:fetched_at", now.isoformat())
        self.store.delete_cursor(f"{prefix}:error")
        self.store.delete_cursor(f"{prefix}:failing_since")

    def _event(self, feed: Feed, entry: Any, now: datetime) -> Event | None:
        link = (entry.get("link") or "").strip()
        if not link:
            return None
        canonical = canonical_url(link)
        source_id = f"{feed.id}:{entry.get('id') or canonical}"
        # Within one feed, one canonical link is one article, even when its guid changes.
        for known in self.store.by_canonical([canonical])[canonical]:
            if known.source == Source.RSS and known.source_id.startswith(f"{feed.id}:"):
                source_id = known.source_id
                break

        title = strip_html(entry.get("title") or "") or link
        summary = entry.get("summary") or ""
        companies = [feed.company] if feed.company else []
        for company_id, words in self.company_words.items():
            if words and company_id not in companies and words.search(title):
                companies.append(company_id)

        metrics: dict[str, int] = {}
        raw = _json_safe(dict(entry))
        if urlsplit(feed.url).hostname == "hnrss.org":
            if m := _POINTS.search(summary):
                metrics["points"] = int(m.group(1))
            if m := _COMMENTS.search(summary):
                metrics["comments"] = int(m.group(1))
            comments_url = entry.get("comments")
            if not comments_url and (m := _COMMENTS_URL.search(summary)):
                comments_url = m.group(1)
            if comments_url:
                raw["comments_url"] = comments_url

        return Event(
            source=Source.RSS,
            kind=EventKind.ARTICLE,
            source_id=source_id,
            url=link,
            canonical_url=canonical,
            title=title,
            text=strip_html(summary)[:MAX_TEXT_CHARS],
            author=entry.get("author") or None,
            occurred_at=_when(entry, "published") or _when(entry, "updated") or now,
            observed_at=now,
            companies=companies,
            categories=[feed.category],
            tags=[f"feed:{feed.id}", f"priority:{feed.priority}"],
            metrics=metrics,
            raw=raw,
        )

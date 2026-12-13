"""Find and read the YC companies' own feeds.

`discover_all` looks for a feed on each company's site (the homepage's `<link rel="alternate">`
first, then a few common paths) and records the finding, `None` included, so a site without one
is looked at again only after `yc.feed_recheck`. `collect_yc_feeds` reads every feed found, once,
through the RSS collector, so links, summaries, conditional GETs and the first-fetch backfill
behave exactly as they do for the curated feeds. Each entry becomes an `rss`/`article` event in
category `yc`, linked to its company as `yc-<slug>` and tagged `yc` and `feed:yc-<slug>`.
"""

from __future__ import annotations

import io
import logging
from datetime import datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

import feedparser
import httpx

from ainews.config import Feed, MonitoringConfig
from ainews.events import Event
from ainews.sources.rss.collector import CollectResult, RssCollector
from ainews.store import Store

log = logging.getLogger(__name__)

FEED_TYPES = {"application/rss+xml", "application/atom+xml"}
FEED_PATHS = (
    "/feed",
    "/rss.xml",
    "/feed.xml",
    "/atom.xml",
    "/blog/rss.xml",
    "/blog/feed.xml",
    "/blog/feed",
)


class _FeedLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link":
            return
        a = {k.lower(): (v or "").strip() for k, v in attrs}
        rels = a.get("rel", "").lower().split()
        if "alternate" in rels and a.get("type", "").lower() in FEED_TYPES and a.get("href"):
            self.hrefs.append(a["href"])


def _is_feed(client: httpx.Client, url: str) -> bool:
    response = client.get(url)
    if response.status_code != 200:
        return False
    return bool(feedparser.parse(io.BytesIO(response.content)).entries)


def discover_feed(client: httpx.Client, website: str) -> str | None:
    """The company's feed URL, or None when none answers 200 with entries. Any error is None."""
    website = (website or "").strip()
    if not website:
        return None
    try:
        candidates: list[str] = []
        home = client.get(website)
        if home.status_code == 200:
            parser = _FeedLinks()
            parser.feed(home.text)
            parser.close()
            # relative links resolve against the page as served, after any redirect
            candidates += [urljoin(str(home.url), href) for href in parser.hrefs]
        candidates += [urljoin(website, path) for path in FEED_PATHS]
        for url in dict.fromkeys(candidates):
            if _is_feed(client, url):
                return url
    except Exception as ex:  # a site that errors in any way has no usable feed
        log.info("yc feed discovery for %s failed: %s", website, ex)
    return None


def in_batches(cfg: MonitoringConfig, company: dict) -> bool:
    """Whether a stored company is in a configured batch ("Fall 2026" matches `fall-2026`)."""
    batch = "-".join((company.get("batch") or "").lower().split())
    return batch in cfg.yc.batches


def discover_all(store: Store, cfg: MonitoringConfig, client: httpx.Client, now: datetime) -> int:
    """Look for a feed at every company not checked within `yc.feed_recheck`. Returns how many
    companies in the configured batches now have a feed."""
    for company in store.yc_companies():
        if not in_batches(cfg, company):
            continue
        checked = company.get("feed_checked_at")
        if checked and now - datetime.fromisoformat(checked) < cfg.yc.feed_recheck:
            continue
        store.set_yc_feed(company["slug"], discover_feed(client, company["website"]), now)
    return sum(1 for c in store.yc_companies() if in_batches(cfg, c) and c.get("feed_url"))


class _YcCollector(RssCollector):
    def _event(self, feed: Feed, entry: Any, now: datetime) -> Event | None:
        event = super()._event(feed, entry, now)
        if event is not None:
            event.companies = [feed.company]  # its own company only, not those named in titles
            event.tags.append("yc")
        return event


def _feed(company: dict) -> Feed:
    # Built without validation: a YC slug is not held to the curated feeds' id pattern.
    slug = company["slug"]
    return Feed.model_construct(
        id=f"yc-{slug}",
        name=company["name"],
        url=company["feed_url"],
        company=f"yc-{slug}",
        category="yc",
        priority=2,
        interval=None,
        require_keywords=[],
    )


def collect_yc_feeds(
    store: Store, cfg: MonitoringConfig, client: httpx.Client, now: datetime
) -> int:
    """Read every company feed once and store each new entry. Returns the number of new events."""
    collector = _YcCollector(store, cfg, client)
    result = CollectResult()
    for company in store.yc_companies():
        if not in_batches(cfg, company) or not company.get("feed_url"):
            continue
        feed = _feed(company)
        try:
            collector._collect_feed(feed, now, result)
        except Exception as ex:  # one bad feed is logged and skipped
            log.warning("yc feed %s failed: %s", feed.id, ex)
    return result.new

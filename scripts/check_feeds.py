"""Fetch every configured feed once, live, and print one line per feed.

    uv run python scripts/check_feeds.py [config/monitoring.yaml]

A tool for people, not part of the test suite: it uses the network.
Exits 1 if fewer than 80 % of the feeds return entries.
"""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import feedparser
import httpx

from ainews.config import load_config


def newest(entries: list) -> str:
    dates = [
        datetime(*t[:6], tzinfo=UTC)
        for e in entries
        if (t := e.get("published_parsed") or e.get("updated_parsed"))
    ]
    return max(dates).strftime("%Y-%m-%d") if dates else "-"


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "config/monitoring.yaml")
    cfg = load_config(path)
    feeds = cfg.rss.feeds
    ok = 0
    with httpx.Client(
        headers={"User-Agent": cfg.rss.user_agent}, timeout=20.0, follow_redirects=True
    ) as client:
        for feed in feeds:
            try:
                resp = client.get(feed.url)
                status = str(resp.status_code)
                entries = feedparser.parse(resp.content).entries if resp.is_success else []
            except httpx.HTTPError as e:
                status, entries = type(e).__name__, []
            ok += bool(entries)
            print(f"{status:>5}  {len(entries):>4}  {newest(entries):>10}  {feed.id}")
            time.sleep(0.2)
    share = ok / len(feeds) if feeds else 0.0
    print(f"{ok}/{len(feeds)} feeds returned entries ({share:.0%})")
    return 0 if share >= 0.8 else 1


if __name__ == "__main__":
    sys.exit(main())

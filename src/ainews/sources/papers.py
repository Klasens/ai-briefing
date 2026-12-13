"""Hugging Face Daily Papers: the day's notable papers, ranked by the community's upvotes.

`<api>?date=<day>&limit=100` returns a list of entries, each with a `paper` (its arXiv id, title,
abstract, authors, upvotes and `submittedOnDailyAt`), an optional `organization` and
`numComments`. A paper belongs to the day of the list it appears in: `occurred_at` is that date
(06:00 New York), not `submittedOnDailyAt`, which is usually the evening before (filing by it put
every paper a day early, 2026-11-08). For a past day `observed_at` is the same, so a backfill lands
on its own date and not in today's brief; for today's list it is the fetch time, so the brief's
window picks the papers up as they come. Seeing a paper again refreshes its upvotes and comments
(`Store.save`).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from ainews.config import MonitoringConfig
from ainews.events import Event, EventKind, Source, utcnow
from ainews.store import Store

log = logging.getLogger(__name__)

PAPER_URL = "https://huggingface.co/papers/{id}"
MAX_AUTHORS = 8


LISTED_AT = time(6, 0)  # a list's papers are filed at 06:00 on its date, before the morning brief


def _event(entry: dict, listed: datetime, seen: datetime) -> Event:
    paper = entry["paper"]
    pid = paper["id"]
    org = entry.get("organization") or paper.get("organization") or {}
    return Event(
        source=Source.PAPERS,
        kind=EventKind.PAPER,
        source_id=pid,
        url=PAPER_URL.format(id=pid),
        title=(paper.get("title") or entry.get("title") or pid).strip(),
        text=(paper.get("summary") or entry.get("summary") or "").strip(),
        author=org.get("fullname") or "",
        occurred_at=listed,
        observed_at=seen,
        categories=["paper"],
        tags=["paper"],
        metrics={
            "upvotes": int(paper.get("upvotes") or 0),
            "comments": int(entry.get("numComments") or 0),
        },
        raw={
            "arxiv_id": pid,
            "project_page": paper.get("projectPage") or "",
            "authors": [a.get("name", "") for a in (paper.get("authors") or [])[:MAX_AUTHORS]],
        },
    )


def collect_papers(
    store: Store, cfg: MonitoringConfig, client: httpx.Client, day: date
) -> tuple[int, int]:
    """Fetch the papers listed on `day` and store them. Returns (new, listed).

    A 404 or an empty list is a day with no papers (0, 0); any other HTTP error raises.
    """
    resp = client.get(cfg.papers.api, params={"date": day.isoformat(), "limit": 100})
    if resp.status_code == 404:
        return 0, 0
    resp.raise_for_status()
    entries = resp.json()
    if not isinstance(entries, list):
        raise ValueError(f"daily papers {day}: expected a list, got {type(entries).__name__}")
    tz = ZoneInfo(cfg.digest.timezone)
    listed = datetime.combine(day, LISTED_AT, tzinfo=tz)
    seen = utcnow() if day >= datetime.now(tz).date() else listed
    new = sum(store.save(_event(e, listed, seen)).new for e in entries)
    log.info("papers: %s, %d listed, %d new", day, len(entries), new)
    return new, len(entries)


def shown_papers(store: Store, cfg: MonitoringConfig, day: date) -> list[Event]:
    """The papers Research shows for `day`: those listed on it, most upvoted first, at most
    `papers.show`."""
    tz = ZoneInfo(cfg.digest.timezone)
    start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
    papers = store.query(since=start, until=start + timedelta(days=1), source="papers", limit=1000)
    papers.sort(key=lambda e: (-e.metrics.get("upvotes", 0), e.occurred_at, e.id))
    return papers[: cfg.papers.show]

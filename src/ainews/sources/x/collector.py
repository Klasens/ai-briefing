"""Find posts over the engagement floors and store them as `viral_post` events.

Why a rolling lookback window and not `since_id`: a post usually crosses a like threshold hours
after it is posted. With `since_id` we would only ever see posts newer than the last run, which
are mostly too young to have crossed anything. Instead every run searches the last
`x.lookback` (default 24h) with the floors in the query, and the store deduplicates by post id;
a post seen again just gets its metrics refreshed.

Schedule: the worker runs this at fixed times (default 07:00 and 19:00 America/New_York, see
`x.schedule`); `ainews x collect` runs it on demand. Each run searches the full lookback window,
so the window must cover the gap between runs (config validation enforces it).

Cost: X bills each returned post once per UTC day (it deduplicates within the day), so a second
run in the same UTC day pays only for posts that are new since the first. The local meter mirrors
that: it counts unique post ids per UTC day, and the monthly budget is checked against that count.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

import httpx

from ainews.config import MonitoringConfig
from ainews.events import Event, EventKind, Source, utcnow
from ainews.sources.x.client import RateLimited, XClient
from ainews.sources.x.query import SearchQuery, build_queries
from ainews.store import Store

log = logging.getLogger(__name__)


# X returns at least 10 posts per request (max_results is 10..100), so the budget only allows a
# request while at least this many billable posts are left.
MIN_PAGE = 10
# Hard stop on pages per query per run, independent of what X's pagination says.
MAX_PAGES_PER_QUERY = 10
# Per-day billing rows are only needed for the current month; keep a margin.
USAGE_RETENTION_DAYS = 40
LAST_RUN_CURSOR = "x:last_run"


def collect_x(client: XClient, store: Store, config: MonitoringConfig) -> int:
    """Returns the number of new events stored.

    Failure handling: a 400 (bad query) skips that query and the run continues; 401/402/403
    (token, credits, access level) and 429 (rate limit) stop the run; other HTTP and network
    errors stop the run too. Everything metered before the failure stays metered. The scheduler
    retries at the next scheduled run, re-searching the same window.
    """
    try:
        return _collect(client, store, config)
    finally:
        store.set_cursor(LAST_RUN_CURSOR, utcnow().isoformat())


def last_run(store: Store) -> datetime | None:
    """When the X collector last ran (scheduled or manual), for missed-slot detection."""
    value = store.get_cursor(LAST_RUN_CURSOR)
    return datetime.fromisoformat(value) if value else None


def _collect(client: XClient, store: Store, config: MonitoringConfig) -> int:
    store.prune_x_reads(older_than_days=USAGE_RETENTION_DAYS)
    start_time = utcnow() - config.x.lookback
    budget_left = config.x.monthly_post_budget - store.x_posts_billed_this_month()
    new = 0

    for q in build_queries(config):
        if budget_left < MIN_PAGE:
            log.warning(
                "X monthly post budget reached (%d billable, budget %d); skipping remaining "
                "queries until next month",
                config.x.monthly_post_budget - budget_left,
                config.x.monthly_post_budget,
            )
            break
        try:
            added, billed = _run_query(client, store, config, q, start_time, budget_left)
        except RateLimited as e:
            log.warning("%s; stopping this run", e)
            break
        except httpx.HTTPStatusError as e:
            status, body = e.response.status_code, e.response.text[:300]
            if status == 400:
                log.error(
                    "query %s rejected by X (400), skipping it: %s | %s", q.name, q.query, body
                )
                continue
            if status in (401, 402, 403):
                log.error(
                    "X refused the request (%d): check the bearer token, credits and "
                    "access level. Stopping this run. %s",
                    status,
                    body,
                )
            else:
                log.error("X error %d; stopping this run. %s", status, body)
            break
        except httpx.TransportError as e:
            log.error("network error talking to X (%s); stopping this run", e)
            break
        new += added
        budget_left -= billed

    return new


def _run_query(
    client: XClient,
    store: Store,
    config: MonitoringConfig,
    q: SearchQuery,
    start_time: datetime,
    budget_left: int,
) -> tuple[int, int]:
    """Returns (new events, billable posts read)."""
    read = billed = added = 0
    next_token = None
    for _page in range(MAX_PAGES_PER_QUERY):
        query_room = config.x.max_posts_per_query - read
        budget_room = budget_left - billed
        if query_room <= 0 or budget_room < MIN_PAGE:
            break
        # max_results >= MIN_PAGE always fits budget_room, so the budget is never exceeded.
        want = max(MIN_PAGE, min(query_room, budget_room))
        resp = client.search_recent(q.query, start_time, max_results=want, next_token=next_token)
        posts = resp.get("data") or []
        read += len(posts)
        billed += store.record_x_usage([p["id"] for p in posts])

        users = {u["id"]: u for u in (resp.get("includes") or {}).get("users", [])}
        for post in posts:
            metrics = post.get("public_metrics") or {}
            if not q.thresholds.passes(metrics):
                continue  # the query should have excluded it; trust our own check too
            event = to_event(post, users.get(post.get("author_id", "")), q, config)
            if store.save(event).new:
                added += 1
                log.info("viral post [%s]: %s", q.name, event.title)

        next_token = (resp.get("meta") or {}).get("next_token")
        if not next_token or not posts:
            break
    log.debug("query %s: %d posts, %d billable, %d new", q.name, read, billed, added)
    return added, billed


def to_event(post: dict, user: dict | None, q: SearchQuery, config: MonitoringConfig) -> Event:
    text = (post.get("note_tweet") or {}).get("text") or post.get("text", "")
    username = (user or {}).get("username")
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    return Event(
        source=Source.X,
        kind=EventKind.VIRAL_POST,
        source_id=post["id"],
        url=f"https://x.com/{username or 'i'}/status/{post['id']}",
        title=f"@{username or post.get('author_id', '?')}: {first_line[:120]}",
        text=text,
        author=username,
        occurred_at=datetime.fromisoformat(post["created_at"].replace("Z", "+00:00")),
        companies=sorted(set(q.companies) | match_companies(text, username, config)),
        tags=[q.name],
        metrics={k: int(v) for k, v in (post.get("public_metrics") or {}).items()},
        raw={"post": post, "user": user, "query": q.query},
    )


def match_companies(text: str, username: str | None, config: MonitoringConfig) -> set[str]:
    lowered = text.lower()
    handle = (username or "").lower()
    found = set()
    for c in config.companies:
        by_handle = handle in (h.lower() for h in c.x_handles)
        by_keyword = any(re.search(rf"\b{re.escape(k.lower())}\b", lowered) for k in c.keywords)
        if by_handle or by_keyword:
            found.add(c.id)
    return found

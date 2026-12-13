"""Turn new changedetection snapshots into `page_changed` events.

Pull, not push: each poll lists watches, and for any watch whose `last_changed` moved past our
cursor, reads its snapshot history and diffs each new snapshot against the one before it. If this
service is down for a day, the next poll catches up from the history; nothing is lost the way a
missed webhook would be. One event per (watch, snapshot timestamp).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

from ainews.config import MonitoringConfig
from ainews.events import Event, EventKind, Source
from ainews.sources.web.client import ChangeDetectionClient
from ainews.store import Store

log = logging.getLogger(__name__)


def _cursor(uuid: str) -> str:
    return f"web:watch:{uuid}:last_snapshot"


def collect_web(client: ChangeDetectionClient, store: Store, config: MonitoringConfig) -> int:
    """Returns the number of new events stored.

    Only watches carrying the managed tag or the YC managed tag are read. Config and the YC
    company list are the source of truth for what is monitored; changedetection's sample watches
    and anything added by hand in the UI are not collected. A trivial change on a YC watch (see
    `trivial_change`) stores no event but still advances the cursor."""
    pages = config.page_index()
    tag_titles = {uuid: t["title"] for uuid, t in client.list_tags().items()}
    managed = {uuid for uuid, title in tag_titles.items() if title == config.web.managed_tag}
    yc = {uuid for uuid, title in tag_titles.items() if title == config.yc.managed_tag}
    new = 0

    for uuid, watch in client.list_watches().items():
        watch_tags = watch.get("tags") or []
        is_yc = bool(yc.intersection(watch_tags))
        if not is_yc and not managed.intersection(watch_tags):
            continue
        last_snapshot = store.get_cursor(_cursor(uuid))
        if not watch.get("last_changed"):
            continue  # only the baseline snapshot so far
        if last_snapshot and int(watch["last_changed"]) <= int(last_snapshot):
            continue

        timestamps = sorted(client.history(uuid), key=int)
        if len(timestamps) < 2:
            continue
        if last_snapshot is None:
            # First time we see this watch: changes before we started are not news to us.
            # Record only the latest change, so a fresh install does not replay months of history.
            start = len(timestamps) - 1
        else:
            newer = [i for i, ts in enumerate(timestamps) if int(ts) > int(last_snapshot)]
            if not newer:
                continue
            start = max(newer[0], 1)

        for prev_ts, ts in zip(timestamps[start - 1 : -1], timestamps[start:], strict=True):
            diff = client.difference(uuid, prev_ts, ts) or ""
            if is_yc and trivial_change(diff):  # judged before truncation adds its marker line
                log.debug("trivial change skipped: %s %s", watch["url"], ts)
                continue
            event = _event(config, pages, tag_titles, uuid, watch, prev_ts, ts, diff)
            if store.save(event).new:
                new += 1
                log.info("page changed: %s", event.title)
        store.set_cursor(_cursor(uuid), timestamps[-1])

    return new


_MARKERS = (
    ("(removed)", "del"),
    ("(changed)", "del"),
    ("(added)", "add"),
    ("(into)", "add"),
    ("-", "del"),
    ("+", "add"),
)


def parse_diff_line(line: str) -> tuple[str, str]:
    """One line of a page change as `(side, text)`: `del` for `(removed)`, `(changed)` (the old
    text) and `-`; `add` for `(added)`, `(into)` (the new text) and `+`; `""` and the line as
    it is otherwise. The marker and the spaces after it are dropped from `text`."""
    for marker, side in _MARKERS:
        if line.startswith(marker):
            return side, line[len(marker) :].strip()
    return "", line


def trivial_change(diff: str) -> bool:
    """Whether a diff changes nothing but digits, whitespace and punctuation ("(c) 2025" to
    "(c) 2026", a visitor count), or adds and removes nothing at all.

    Lines are read by `parse_diff_line`, so both `-`/`+` and changedetection's own markers
    count. A line in any other shape makes the change count as real."""
    sides: dict[str, list[str]] = {"del": [], "add": []}
    for line in diff.splitlines():
        if not line.strip():
            continue
        side, text = parse_diff_line(line)
        if not side:
            return False
        letters = re.sub(r"[\W\d_]+", "", text)
        if letters:
            sides[side].append(letters)
    return sides["del"] == sides["add"]


def _event(config, pages, tag_titles, uuid, watch, prev_ts, ts, diff) -> Event:
    limit = config.web.max_diff_chars
    if len(diff) > limit:
        diff = diff[:limit] + f"\n... [{len(diff) - limit} more characters]"

    titles = [tag_titles.get(t, "") for t in watch.get("tags") or []]
    companies = sorted(t.split(":", 1)[1] for t in titles if t.startswith("company:"))
    categories = sorted(t.split(":", 1)[1] for t in titles if t.startswith("category:"))
    # config wins if tags were edited by hand; a YC watch keeps its own tags
    if config.yc.managed_tag not in titles and watch["url"] in pages:
        company, page = pages[watch["url"]]
        companies, categories = [company.id], [page.category]

    name = watch.get("title") or watch.get("page_title") or watch["url"]
    return Event(
        source=Source.WEB,
        kind=EventKind.PAGE_CHANGED,
        source_id=f"{uuid}:{ts}",
        url=watch["url"],
        title=f"Changed: {name}",
        text=diff,
        occurred_at=datetime.fromtimestamp(int(ts), UTC),
        companies=companies,
        categories=categories,
        tags=[t for t in titles if t and ":" not in t],
        raw={"watch_uuid": uuid, "from_snapshot": prev_ts, "to_snapshot": ts},
    )

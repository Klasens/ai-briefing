"""The morning push: one ntfy notification per digest date, linking to that day's brief
(Home), which says when it is not built yet and points to News.

The cursor `ntfy:last_sent` holds the date of the last digest pushed, so a rebuild or a worker
restart on the same day stays quiet. A failed POST leaves the cursor alone; the worker's
`push.retry` job calls `push_pending` every 15 minutes, which pushes the newest digest if it has
not been sent and its slot was less than 12 hours ago. A digest that fails to build sends a push
saying so (`notify_failure`), and `notify_test` checks the setup by hand.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date, datetime, timedelta

import httpx

from ainews.config import MonitoringConfig
from ainews.digest import Digest, load_digest, window_end
from ainews.settings import Settings
from ainews.store import Store

log = logging.getLogger(__name__)

LAST_SENT_CURSOR = "ntfy:last_sent"
RETRY_WINDOW = timedelta(hours=12)  # how long after the slot a missed push is still worth sending
MAX_PROBLEMS = 3


def title(d: Digest) -> str:
    return f"AI news, {d.date:%A} {d.date.day} {d.date:%b}"


def body(d: Digest, problems: Sequence[str] = ()) -> str:
    items = [i for s in d.sections for i in s.items]
    if not items:
        lines = ["Nothing new since the last digest."]
    else:
        lines = [f"{len(items)} item{'s' if len(items) != 1 else ''}"]
        lines += [f"- {i.lead.title}" for i in items[:3]]
    lines += [f"! {p}" for p in problems[:MAX_PROBLEMS]]
    if len(problems) > MAX_PROBLEMS:
        lines.append(f"+{len(problems) - MAX_PROBLEMS} more")
    return "\n".join(lines)


def _post(settings: Settings, client: httpx.Client, text: str, headers: dict, what: str) -> bool:
    """POST one notification. True when ntfy accepted it; never raises."""
    if not settings.ntfy_enabled:
        log.warning("ntfy is not configured (NTFY_URL and NTFY_TOPIC); no push sent")
        return False
    headers = dict(headers)
    if settings.ntfy_token and settings.ntfy_token.get_secret_value():
        headers["Authorization"] = f"Bearer {settings.ntfy_token.get_secret_value()}"
    url = f"{settings.ntfy_url.rstrip('/')}/{settings.ntfy_topic}"
    try:
        resp = client.post(url, content=text.encode(), headers=headers, timeout=15)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("ntfy push for %s failed: %s", what, exc)
        return False
    except Exception:  # never let the push take the worker down
        log.exception("ntfy push for %s failed", what)
        return False
    return True


def notify_digest(
    digest: Digest,
    settings: Settings,
    client: httpx.Client,
    store: Store,
    force: bool = False,
    problems: Sequence[str] = (),
) -> bool:
    """Push `digest` to ntfy once for its date. True only when a push was sent; never raises."""
    if not settings.ntfy_enabled:
        log.warning("ntfy is not configured (NTFY_URL and NTFY_TOPIC); no push sent")
        return False
    day = digest.date.isoformat()
    try:
        last = store.get_cursor(LAST_SENT_CURSOR)
    except Exception:
        log.exception("ntfy cursor unreadable; no push sent for %s", day)
        return False
    # The cursor holds one date, so a date at or before it counts as already pushed.
    if last and day <= last and not force:
        log.info("digest %s is not newer than the last push (%s); not sending", day, last)
        return False

    headers = {"Title": title(digest), "Tags": "newspaper", "Priority": "default"}
    if settings.ainews_public_url:
        headers["Click"] = f"{settings.ainews_public_url.rstrip('/')}/brief/{day}"
    if not _post(settings, client, body(digest, problems), headers, day):
        return False

    if last is None or day > last:
        try:
            store.set_cursor(LAST_SENT_CURSOR, day)
        except Exception:
            log.exception("ntfy push for %s sent, but the cursor was not saved", day)
    return True


def current_problems(
    store: Store, cfg: MonitoringConfig, settings: Settings, now: datetime, day: date
) -> list[str]:
    """What is wrong now, less the unsent push for `day` that is about to go out."""
    from ainews.health import check  # health imports this module

    return [p for p in check(store, cfg, settings, now).problems if p != f"push for {day} not sent"]


def push_pending(
    store: Store, cfg: MonitoringConfig, settings: Settings, client: httpx.Client, now: datetime
) -> bool:
    """Push the newest digest if it was not pushed and its slot was under 12 hours ago.

    True only when a push was sent; never raises.
    """
    try:
        d = load_digest(store)
        if d is None:
            return False
        day = d.date.isoformat()
        last = store.get_cursor(LAST_SENT_CURSOR)
        if last and day <= last:
            return False
        slot = window_end(cfg, d.date)
        if not slot <= now <= slot + RETRY_WINDOW:
            return False
        problems = current_problems(store, cfg, settings, now, d.date)
        return notify_digest(d, settings, client, store, problems=problems)
    except Exception:
        log.exception("push retry failed")
        return False


def notify_failure(
    day: date, error: str, settings: Settings, client: httpx.Client, store: Store
) -> bool:
    """Say the digest for `day` failed to build. Leaves `ntfy:last_sent` alone; never raises."""
    headers = {
        "Title": f"AI news: digest for {day.isoformat()} failed",
        "Tags": "warning",
        "Priority": "high",
    }
    return _post(settings, client, error, headers, f"{day.isoformat()} failure")


def notify_test(settings: Settings, client: httpx.Client) -> bool:
    """Send a test push. True when ntfy accepted it; never raises."""
    return _post(settings, client, "ainews test push", {"Title": "ainews test push"}, "test")

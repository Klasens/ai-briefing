"""A daily homepage watch for every YC company with a site and no feed.

Each watch carries the YC managed tag (default `ainews-yc`), `category:yc` and
`company:yc-<slug>`, and is checked every `yc.homepage_interval` with the plain fetcher. A watch
whose company has left the configured batches, or now has a feed, is paused, not deleted, so its
history survives. `sync_watches` never touches these watches: they carry a different managed tag.
"""

from __future__ import annotations

import logging

from ainews.config import MonitoringConfig
from ainews.sources.web.client import ChangeDetectionClient, interval_payload
from ainews.sources.web.sync import SyncReport, _ensure_tags, _normalize
from ainews.sources.yc.feeds import in_batches
from ainews.store import Store

log = logging.getLogger(__name__)


def sync_yc_watches(
    client: ChangeDetectionClient, store: Store, cfg: MonitoringConfig, dry_run: bool = False
) -> SyncReport:
    report = SyncReport()
    managed = cfg.yc.managed_tag
    companies = [
        c
        for c in store.yc_companies()
        if in_batches(cfg, c) and (c.get("website") or "").strip() and not c.get("feed_url")
    ]

    wanted_titles = {managed, "category:yc"} | {f"company:yc-{c['slug']}" for c in companies}
    tags = _ensure_tags(client, wanted_titles, dry_run)

    existing = client.list_watches()
    managed_uuid = tags.get(managed)
    titles = {u: t["title"] for u, t in client.list_tags().items()}

    def key(watch: dict) -> str:
        # by company, not URL: two companies may share a homepage
        found = [titles.get(t, "") for t in watch.get("tags") or []]
        return next((t for t in found if t.startswith("company:yc-")), watch["url"])

    ours = {key(w): u for u, w in existing.items() if managed_uuid in (w.get("tags") or [])}
    wanted = set()

    for company in companies:
        url = company["website"].strip()
        wanted.add(f"company:yc-{company['slug']}")
        payload = {
            "url": url,
            "title": f"YC: {company['name']} ({company['batch']})",
            "tags": sorted(
                {tags[managed], tags["category:yc"], tags[f"company:yc-{company['slug']}"]}
            ),
            "time_between_check": interval_payload(cfg.yc.homepage_interval),
            "time_between_check_use_default": False,
            "fetch_backend": "html_requests",
            "paused": False,
        }
        uuid = ours.get(f"company:yc-{company['slug']}")
        if uuid is None:
            if not dry_run:
                client.create_watch(payload)
            report.created.append(url)
            continue
        current = client.get_watch(uuid)
        drift = [k for k, v in payload.items() if _normalize(current.get(k)) != _normalize(v)]
        if drift:
            if not dry_run:
                client.update_watch(uuid, payload)
            report.updated.append(url)
            log.debug("yc watch %s drifted on %s", url, drift)
        else:
            report.unchanged.append(url)

    for name, uuid in ours.items():
        if name in wanted or existing[uuid].get("paused"):
            continue
        if not dry_run:
            client.update_watch(uuid, {"paused": True})
        report.paused.append(existing[uuid]["url"])

    return report

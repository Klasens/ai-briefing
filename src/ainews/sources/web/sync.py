"""Make changedetection's watches match config/monitoring.yaml.

Config is the source of truth for the pages it lists. Each managed watch carries three tags:
the managed tag (default `ainews`), `company:<id>` and `category:<name>`. Watches without the
managed tag were added by hand in the UI and are left alone. A managed watch whose URL was removed
from config is paused, not deleted, so its history survives. Deleting is left to the UI on
purpose.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ainews.config import MonitoringConfig
from ainews.sources.web.client import ChangeDetectionClient, interval_payload

log = logging.getLogger(__name__)


@dataclass
class SyncReport:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    paused: list[str] = field(default_factory=list)


def _ensure_tags(client: ChangeDetectionClient, titles: set[str], dry_run: bool) -> dict[str, str]:
    by_title = {t["title"]: uuid for uuid, t in client.list_tags().items()}
    for title in sorted(titles - by_title.keys()):
        by_title[title] = "(new)" if dry_run else client.create_tag(title)
    return by_title


def sync_watches(
    client: ChangeDetectionClient, config: MonitoringConfig, dry_run: bool = False
) -> SyncReport:
    report = SyncReport()
    managed = config.web.managed_tag

    wanted_titles = {managed}
    for company in config.companies:
        wanted_titles.add(f"company:{company.id}")
        wanted_titles.update(f"category:{p.category}" for p in company.pages)
    tags = _ensure_tags(client, wanted_titles, dry_run)

    # YC homepage watches belong to `sources.yc.watches`; this sync never sees them.
    yc_uuids = {u for u, t in client.list_tags().items() if t["title"] == config.yc.managed_tag}
    existing = {
        u: w
        for u, w in client.list_watches().items()
        if not yc_uuids.intersection(w.get("tags") or [])
    }
    by_url = {w["url"]: uuid for uuid, w in existing.items()}
    configured_urls = set()

    for company in config.companies:
        for page in company.pages:
            configured_urls.add(page.url)
            tag_uuids = {
                tags[managed],
                tags[f"company:{company.id}"],
                tags[f"category:{page.category}"],
            }
            payload = {
                "url": page.url,
                "title": page.title or f"{company.name}: {page.category}",
                "tags": sorted(tag_uuids),
                "time_between_check": interval_payload(page.interval or config.web.check_interval),
                "time_between_check_use_default": False,
                "fetch_backend": page.fetch_backend,
                "paused": False,
            }
            if page.include_filters:
                payload["include_filters"] = page.include_filters

            uuid = by_url.get(page.url)
            if uuid is None:
                if not dry_run:
                    client.create_watch(payload)
                report.created.append(page.url)
                continue

            current = client.get_watch(uuid)
            drift = [k for k, v in payload.items() if _normalize(current.get(k)) != _normalize(v)]
            if drift:
                if not dry_run:
                    client.update_watch(uuid, payload)
                report.updated.append(page.url)
                log.debug("watch %s drifted on %s", page.url, drift)
            else:
                report.unchanged.append(page.url)

    managed_uuid = tags.get(managed)
    for uuid, watch in existing.items():
        if watch["url"] in configured_urls or managed_uuid not in (watch.get("tags") or []):
            continue
        if not dry_run:
            client.update_watch(uuid, {"paused": True})
        report.paused.append(watch["url"])

    return report


def _normalize(value: object) -> object:
    if isinstance(value, list):
        return sorted(value)
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if v}
    return value

"""Keep the configured YC batches in the store, from the batch API (`<api>/<batch>.json`).

Each batch is a JSON list of companies with `slug`, `name`, `batch` ("Fall 2026"), `website` and
`one_liner`. A failed batch raises, so a half-fetched list is never mistaken for a complete one.
"""

from __future__ import annotations

import logging

import httpx

from ainews.config import MonitoringConfig
from ainews.store import Store

log = logging.getLogger(__name__)


def _row(company: dict) -> dict:
    return {
        "slug": company["slug"],
        "name": company.get("name") or company["slug"],
        "batch": company.get("batch") or "",
        "website": company.get("website") or "",
        "one_liner": company.get("one_liner") or "",
    }


def refresh_companies(store: Store, cfg: MonitoringConfig, client: httpx.Client) -> int:
    """Fetch every configured batch and upsert its companies. Returns the number now stored."""
    base = cfg.yc.api.rstrip("/")
    rows: list[dict] = []
    for batch in cfg.yc.batches:
        resp = client.get(f"{base}/{batch}.json")
        resp.raise_for_status()
        companies = resp.json()
        if not isinstance(companies, list):
            raise ValueError(f"YC batch {batch}: expected a list, got {type(companies).__name__}")
        rows += [_row(c) for c in companies]
    new = store.upsert_yc_companies(rows)
    log.info("yc: %d companies from %d batches, %d new", len(rows), len(cfg.yc.batches), new)
    return len(store.yc_companies())

"""Thin client for the changedetection.io REST API (/api/v1, header x-api-key).

Shapes verified against changedetection.io 0.60.9. Notes from that check:
- POST /watch does not deduplicate by URL; callers must look up existing watches first.
- A per-watch `time_between_check` is ignored unless `time_between_check_use_default` is false.
- GET /watch/{uuid}/history returns {"<unix ts>": "<snapshot path>"}; the first snapshot is the
  baseline, every later one is a detected change.
- GET /watch/{uuid}/difference/{from}/{to}?format=text&changesOnly=true returns only the changed
  lines, prefixed "(added) " / "(removed) ".
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx


def interval_payload(interval: timedelta) -> dict[str, int]:
    total = int(interval.total_seconds())
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    out = {"days": days, "hours": hours, "minutes": minutes, "seconds": seconds}
    return {k: v for k, v in out.items() if v} or {"minutes": 1}


class ChangeDetectionClient:
    def __init__(self, base_url: str, api_key: str, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1",
            headers={"x-api-key": api_key},
            timeout=30,
            transport=transport,
        )

    def close(self) -> None:
        self.http.close()

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        resp = self.http.request(method, path, **kw)
        resp.raise_for_status()
        if not resp.content:
            return None
        if "json" in resp.headers.get("content-type", ""):
            return resp.json()
        return resp.text

    # watches
    def list_watches(self) -> dict[str, dict[str, Any]]:
        return self._req("GET", "/watch") or {}

    def get_watch(self, uuid: str) -> dict[str, Any]:
        return self._req("GET", f"/watch/{uuid}")

    def create_watch(self, payload: dict[str, Any]) -> str:
        return self._req("POST", "/watch", json=payload)["uuid"]

    def update_watch(self, uuid: str, payload: dict[str, Any]) -> None:
        self._req("PUT", f"/watch/{uuid}", json=payload)

    def history(self, uuid: str) -> dict[str, str]:
        return self._req("GET", f"/watch/{uuid}/history") or {}

    def difference(self, uuid: str, from_ts: str, to_ts: str) -> str:
        return self._req(
            "GET",
            f"/watch/{uuid}/difference/{from_ts}/{to_ts}",
            params={"format": "text", "changesOnly": "true"},
        )

    # tags
    def list_tags(self) -> dict[str, dict[str, Any]]:
        return self._req("GET", "/tags") or {}

    def create_tag(self, title: str) -> str:
        return self._req("POST", "/tag", json={"title": title})["uuid"]

"""X API v2 recent search (GET /2/tweets/search/recent), app-only bearer auth."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

TWEET_FIELDS = "created_at,public_metrics,author_id,lang,conversation_id,note_tweet,entities"
USER_FIELDS = "username,name,verified,public_metrics"


class RateLimited(RuntimeError):
    def __init__(self, reset_at: int | None):
        super().__init__(f"X rate limit hit; resets at unix {reset_at}")
        self.reset_at = reset_at


class XClient:
    def __init__(
        self, base_url: str, bearer_token: str, transport: httpx.BaseTransport | None = None
    ):
        self.http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {bearer_token}", "User-Agent": "ainews/0.1"},
            timeout=30,
            transport=transport,
        )

    def close(self) -> None:
        self.http.close()

    def search_recent(
        self,
        query: str,
        start_time: datetime,
        max_results: int = 100,
        next_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "query": query,
            "start_time": start_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "max_results": max(10, min(100, max_results)),  # API accepts 10..100
            "tweet.fields": TWEET_FIELDS,
            "expansions": "author_id",
            "user.fields": USER_FIELDS,
        }
        if next_token:
            params["next_token"] = next_token
        resp = self.http.get("/2/tweets/search/recent", params=params)
        if resp.status_code == 429:
            reset = resp.headers.get("x-rate-limit-reset")
            raise RateLimited(int(reset) if reset else None)
        resp.raise_for_status()
        return resp.json()

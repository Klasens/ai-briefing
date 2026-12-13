"""Collectors against fake HTTP backends shaped like the real APIs."""

import json
import re

import httpx

from ainews.sources.web.client import ChangeDetectionClient
from ainews.sources.web.collector import collect_web
from ainews.sources.web.sync import sync_watches
from ainews.sources.x.client import XClient
from ainews.sources.x.collector import collect_x


class FakeChangeDetection:
    """In-memory stand-in for changedetection.io's /api/v1, matching 0.60.9 responses."""

    def __init__(self):
        self.tags: dict[str, dict] = {}
        self.watches: dict[str, dict] = {}
        self.history: dict[str, dict[str, str]] = {}
        self._n = 0

    def _uuid(self) -> str:
        self._n += 1
        return f"00000000-0000-0000-0000-{self._n:012d}"

    def add_snapshots(self, uuid: str, *timestamps: int) -> None:
        h = self.history.setdefault(uuid, {})
        for ts in timestamps:
            h[str(ts)] = f"/datastore/{uuid}/{ts}.txt"
        self.watches[uuid]["last_changed"] = max(map(int, h)) if len(h) > 1 else 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "k"
        path, method = request.url.path.removeprefix("/api/v1"), request.method
        body = json.loads(request.content) if request.content else None

        if path == "/tags":
            return httpx.Response(200, json=self.tags)
        if path == "/tag" and method == "POST":
            uuid = self._uuid()
            self.tags[uuid] = {"uuid": uuid, "title": body["title"]}
            return httpx.Response(201, json={"uuid": uuid})
        if path == "/watch" and method == "GET":
            return httpx.Response(
                200,
                json={
                    u: {k: w.get(k) for k in ("url", "title", "tags", "last_changed")}
                    for u, w in self.watches.items()
                },
            )
        if path == "/watch" and method == "POST":
            uuid = self._uuid()
            self.watches[uuid] = {**body, "uuid": uuid, "last_changed": 0}
            self.history[uuid] = {}
            return httpx.Response(201, json={"uuid": uuid})
        if m := re.fullmatch(r"/watch/([\w-]+)", path):
            if method == "GET":
                return httpx.Response(200, json=self.watches[m[1]])
            self.watches[m[1]].update(body)
            return httpx.Response(200, json="OK")
        if m := re.fullmatch(r"/watch/([\w-]+)/history", path):
            return httpx.Response(200, json=self.history[m[1]])
        if m := re.fullmatch(r"/watch/([\w-]+)/difference/(\d+)/(\d+)", path):
            assert request.url.params["changesOnly"] == "true"
            return httpx.Response(
                200, text=f"(added) change {m[2]}->{m[3]}", headers={"content-type": "text/plain"}
            )
        return httpx.Response(404)


def test_sync_creates_then_is_idempotent(small_config):
    fake = FakeChangeDetection()
    client = ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))

    first = sync_watches(client, small_config)
    assert len(first.created) == 2
    news = next(w for w in fake.watches.values() if w["url"].endswith("/news"))
    assert news["time_between_check"] == {"minutes": 30}
    assert news["time_between_check_use_default"] is False
    titles = {fake.tags[t]["title"] for t in news["tags"]}
    assert titles == {"ainews", "company:anthropic", "category:announcements"}

    second = sync_watches(client, small_config)
    assert not second.created and not second.updated
    assert len(second.unchanged) == 2


def test_sync_pauses_removed_managed_watch_and_ignores_manual_ones(small_config):
    fake = FakeChangeDetection()
    client = ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))
    sync_watches(client, small_config)
    fake.watches["manual"] = {"url": "https://hand.added/", "tags": [], "last_changed": 0}

    small_config.companies[0].pages.pop()  # drop pricing page
    report = sync_watches(client, small_config)
    assert report.paused == ["https://example.com/pricing"]
    assert "paused" not in fake.watches["manual"]


def test_web_collect_emits_one_event_per_new_snapshot(small_config, store):
    fake = FakeChangeDetection()
    client = ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))
    sync_watches(client, small_config)
    uuid = next(u for u, w in fake.watches.items() if w["url"].endswith("/news"))

    fake.add_snapshots(uuid, 1000)  # baseline only
    assert collect_web(client, store, small_config) == 0

    fake.add_snapshots(uuid, 2000)
    assert collect_web(client, store, small_config) == 1
    assert collect_web(client, store, small_config) == 0  # nothing new

    fake.add_snapshots(uuid, 3000, 4000)
    assert collect_web(client, store, small_config) == 2

    events = store.recent(source="web")
    assert {e.text for e in events} == {
        "(added) change 1000->2000",
        "(added) change 2000->3000",
        "(added) change 3000->4000",
    }
    assert all(e.companies == ["anthropic"] and e.categories == ["announcements"] for e in events)


def test_web_collect_ignores_unmanaged_watches(small_config, store):
    fake = FakeChangeDetection()
    client = ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))
    sync_watches(client, small_config)
    fake.watches["manual"] = {"url": "https://news.ycombinator.com/", "tags": [], "last_changed": 0}
    fake.add_snapshots("manual", 1, 2)
    assert collect_web(client, store, small_config) == 0


def test_web_collect_first_sight_skips_old_history(small_config, store):
    fake = FakeChangeDetection()
    client = ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))
    sync_watches(client, small_config)
    uuid = next(iter(fake.watches))
    fake.add_snapshots(uuid, 1, 2, 3, 4)
    assert collect_web(client, store, small_config) == 1  # only the latest change


def x_response(posts, next_token=None):
    return {
        "data": [
            {
                "id": pid,
                "text": f"Claude does a thing {pid}",
                "author_id": "u1",
                "created_at": "2026-10-16T01:02:03.000Z",
                "public_metrics": {"like_count": likes, "retweet_count": 0, "reply_count": 0},
            }
            for pid, likes in posts
        ],
        "includes": {"users": [{"id": "u1", "username": "someone"}]},
        "meta": {"result_count": len(posts), **({"next_token": next_token} if next_token else {})},
    }


def test_x_collect_dedups_paginates_and_meters(small_config, store):
    small_config.x.topics = []
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        assert request.headers["authorization"] == "Bearer t"
        if "next_token" not in request.url.params:
            return httpx.Response(200, json=x_response([("1", 600), ("2", 50)], next_token="p2"))
        return httpx.Response(200, json=x_response([("3", 700)]))

    client = XClient("https://api.x.com", "t", transport=httpx.MockTransport(handler))
    assert collect_x(client, store, small_config) == 2  # post 2 is below every floor
    assert collect_x(client, store, small_config) == 0  # same posts again: deduplicated
    assert store.count() == 2
    assert store.x_posts_billed_this_month() == 3  # second run re-read the same 3 posts
    assert "(min_likes:500 OR min_reposts:100)" in calls[0]["query"]

    event = store.recent(source="x")[0]
    assert event.url.startswith("https://x.com/someone/status/")
    assert event.companies == ["anthropic"]


def test_x_collect_respects_monthly_budget(small_config, store):
    small_config.x.monthly_post_budget = 10
    store.record_x_usage([str(i) for i in range(10)])
    client = XClient(
        "https://api.x.com",
        "t",
        transport=httpx.MockTransport(
            lambda r: (_ for _ in ()).throw(AssertionError("should not call X"))
        ),
    )
    assert collect_x(client, store, small_config) == 0


def test_x_collect_stops_on_rate_limit(small_config, store):
    client = XClient(
        "https://api.x.com",
        "t",
        transport=httpx.MockTransport(
            lambda r: httpx.Response(429, headers={"x-rate-limit-reset": "1792150000"})
        ),
    )
    assert collect_x(client, store, small_config) == 0

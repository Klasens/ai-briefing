from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ainews.config import MonitoringConfig
from ainews.sources.yc.companies import refresh_companies

BATCHES = {
    "/b/fall-2026.json": [
        {"slug": "acme", "name": "Acme", "batch": "Fall 2026", "website": "https://acme.example",
         "one_liner": "Rockets for ants"},
        {"slug": "nosite", "name": "No Site", "batch": "Fall 2026", "website": None,
         "one_liner": None},
    ],
    "/b/winter-2027.json": [
        {"slug": "beta", "name": "beta", "batch": "Winter 2027", "website": "https://b.example",
         "one_liner": "B"},
    ],
}


def yc_config(*batches: str) -> MonitoringConfig:
    return MonitoringConfig.model_validate({
        "x": {"enabled": False, "thresholds": {"min_likes": 1}},
        "yc": {"enabled": True, "api": "https://mirror.example/b/", "batches": list(batches)},
    })


def client(batches: dict) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        body = batches.get(req.url.path)
        return httpx.Response(200, json=body) if body is not None else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_defaults_and_shipped(shipped_config):
    cfg = yc_config()
    assert cfg.yc.batches == []
    bare = MonitoringConfig.model_validate({"x": {"thresholds": {"min_likes": 1}}})
    assert bare.yc.enabled is False
    assert cfg.yc.refresh_interval == timedelta(days=7) and cfg.yc.feed_recheck == timedelta(days=7)
    assert shipped_config.yc.enabled and "summer-2026" in shipped_config.yc.batches


def test_refresh_stores_and_updates(store):
    batches = {k: [dict(c) for c in v] for k, v in BATCHES.items()}
    cfg, http = yc_config("fall-2026", "winter-2027"), client(batches)
    assert refresh_companies(store, cfg, http) == 3
    rows = store.yc_companies()
    assert [r["slug"] for r in rows] == ["acme", "beta", "nosite"]  # by name, case-insensitive
    nosite = rows[2]
    assert nosite["website"] == "" and nosite["one_liner"] == "" and nosite["feed_url"] is None

    store.set_yc_feed("acme", "https://acme.example/rss.xml", datetime(2026, 10, 23, tzinfo=UTC))
    batches["/b/fall-2026.json"][0]["one_liner"] = "Rockets with wings"
    assert store.upsert_yc_companies([]) == 0
    assert refresh_companies(store, cfg, http) == 3
    acme = store.yc_companies()[0]
    assert acme["one_liner"] == "Rockets with wings"
    assert acme["feed_url"] == "https://acme.example/rss.xml"
    assert acme["feed_checked_at"].startswith("2026-10-23")


def test_upsert_counts_new_slugs(store):
    row = {"slug": "a", "name": "A", "batch": "Fall 2026", "website": "", "one_liner": ""}
    assert store.upsert_yc_companies([row]) == 1
    assert store.upsert_yc_companies([row, {**row, "slug": "b"}]) == 1


def test_failed_batch_raises_and_stores_nothing(store):
    with pytest.raises(httpx.HTTPStatusError):
        refresh_companies(store, yc_config("fall-2026", "nope-2030"), client(BATCHES))
    assert store.yc_companies() == []


# -- company feeds ---------------------------------------------------------------------------

FEED = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>Acme</title>'
    "<item><title>Acme ships</title><link>https://acme.example/blog/ships?utm_source=rss</link>"
    "<guid>ships</guid><pubDate>Thu, 22 Oct 2026 10:00:00 GMT</pubDate>"
    "<description>&lt;b&gt;Shipped.&lt;/b&gt;</description></item>"
    "<item><title>Old news</title><link>https://acme.example/blog/old</link>"
    "<pubDate>Thu, 01 Oct 2026 10:00:00 GMT</pubDate></item>"
    "</channel></rss>"
)


def site_client(seen: list[str]) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        host, path = req.url.host, req.url.path
        if host == "acme.example" and path in ("", "/"):
            return httpx.Response(
                200, text='<link rel="alternate" type="application/atom+xml" href="feeds/a.xml">'
            )
        if host == "acme.example" and path == "/feeds/a.xml":
            return httpx.Response(200, text=FEED)
        if host == "html.example" and path == "/feed":
            return httpx.Response(200, text="<html><body>not a feed</body></html>")
        if host == "html.example" and path == "/blog/feed":
            return httpx.Response(200, text=FEED)
        if host == "down.example":
            raise httpx.ConnectError("down")
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_discover_feed():
    from ainews.sources.yc.feeds import discover_feed

    seen: list[str] = []
    c = site_client(seen)
    assert discover_feed(c, "https://acme.example/") == "https://acme.example/feeds/a.xml"
    # A 200 that is not a feed is passed over; the last common path is still tried.
    assert discover_feed(c, "https://html.example") == "https://html.example/blog/feed"
    assert discover_feed(c, "https://down.example") is None
    assert discover_feed(c, "https://none.example") is None
    n = len(seen)
    assert discover_feed(c, "") is None and len(seen) == n


def test_discover_all_and_collect(tmp_path):
    from ainews.sources.yc.feeds import collect_yc_feeds, discover_all
    from ainews.store import Store

    now = datetime(2026, 10, 23, 12, tzinfo=UTC)
    cfg = yc_config("fall-2026")
    store = Store(str(tmp_path / "y.db"))
    store.upsert_yc_companies([
        {"slug": "acme", "name": "Acme", "batch": "Fall 2026", "website": "https://acme.example",
         "one_liner": "A"},
        {"slug": "down", "name": "Down", "batch": "Fall 2026", "website": "https://down.example",
         "one_liner": "D"},
        {"slug": "gone", "name": "Gone", "batch": "Summer 2026", "website": "https://html.example",
         "one_liner": "G"},
    ])
    seen: list[str] = []
    c = site_client(seen)
    assert discover_all(store, cfg, c, now) == 1
    rows = {r["slug"]: r for r in store.yc_companies()}
    assert rows["down"]["feed_checked_at"] and not rows["down"]["feed_url"]
    assert rows["gone"]["feed_checked_at"] is None  # outside the configured batches
    n = len(seen)
    assert discover_all(store, cfg, c, now + timedelta(days=6)) == 1 and len(seen) == n
    discover_all(store, cfg, c, now + timedelta(days=8))
    assert len(seen) > n  # rechecked after feed_recheck

    assert collect_yc_feeds(store, cfg, c, now) == 1  # the old entry is outside the backfill
    [e] = store.query(category="yc")
    assert e.companies == ["yc-acme"] and e.categories == ["yc"]
    assert {"yc", "feed:yc-acme"} <= set(e.tags)
    assert e.canonical_url == "https://acme.example/blog/ships" and e.text == "Shipped."
    assert collect_yc_feeds(store, cfg, c, now) == 0


def test_collect_skips_a_failing_feed(tmp_path):
    from ainews.sources.yc.feeds import collect_yc_feeds
    from ainews.store import Store

    now = datetime(2026, 10, 23, 12, tzinfo=UTC)
    store = Store(str(tmp_path / "y.db"))
    store.upsert_yc_companies([
        {"slug": "down", "name": "Down", "batch": "Fall 2026", "website": "https://down.example",
         "one_liner": "D"},
        {"slug": "acme", "name": "Acme", "batch": "Fall 2026", "website": "https://acme.example",
         "one_liner": "A"},
    ])
    store.set_yc_feed("down", "https://down.example/feed", now)
    store.set_yc_feed("acme", "https://acme.example/feeds/a.xml", now)
    assert collect_yc_feeds(store, yc_config("fall-2026"), site_client([]), now) == 1


def test_shipped_yc_feeds(shipped_config):
    feeds = {f.id: f for f in shipped_config.rss.feeds}
    assert feeds["yc-launches"].url == "https://hnrss.org/launches"
    assert feeds["yc-blog"].category == "yc" and feeds["yc-blog"].priority == 2


def test_trivial_change():
    from ainews.sources.web.collector import trivial_change

    assert trivial_change("- © 2025 Acme Inc.\n+ © 2026 Acme Inc.")
    assert trivial_change("(changed) Trusted by 1,204 teams\n(into) Trusted by 1,377 teams")
    assert trivial_change("")
    assert not trivial_change("- Rockets for ants\n+ Rockets for ants and bees")
    assert not trivial_change("(added) Now in public beta")
    assert not trivial_change("something in an unknown shape")


# A real page change (2026-10-23), in changedetection's own format.
REAL_DIFF = (
    "(added)                   + Scheduled automations\n"
    "(changed)               Deprecations\n"
    "(into)                 Deprecations\n"
    "(removed)                   Copy Page"
)


def test_parse_diff_line_reads_both_formats():
    from ainews.sources.web.collector import parse_diff_line

    lines = REAL_DIFF.splitlines()
    assert [parse_diff_line(ln) for ln in lines] == [
        ("add", "+ Scheduled automations"),
        ("del", "Deprecations"),
        ("add", "Deprecations"),
        ("del", "Copy Page"),
    ]
    assert parse_diff_line("- old") == ("del", "old")
    assert parse_diff_line("+ new") == ("add", "new")
    assert parse_diff_line("(c) 2026 Acme") == ("", "(c) 2026 Acme")


def test_trivial_change_on_changedetection_format():
    from ainews.sources.web.collector import trivial_change

    assert trivial_change("(changed)   (c) 2025 Acme Inc.\n(into)   (c) 2026 Acme Inc.")
    assert trivial_change("(changed)        Deprecations\n(into)          Deprecations")
    assert not trivial_change(REAL_DIFF)


def test_yc_watches_sync_pause_and_collect(tmp_path, small_config):
    from test_collectors import FakeChangeDetection

    from ainews.sources.web.client import ChangeDetectionClient
    from ainews.sources.web.collector import collect_web
    from ainews.sources.web.sync import sync_watches
    from ainews.sources.yc.watches import sync_yc_watches
    from ainews.store import Store

    small_config.yc.enabled, small_config.yc.batches = True, ["fall-2026"]
    store = Store(str(tmp_path / "w.db"))
    store.upsert_yc_companies([
        {"slug": "acme", "name": "Acme", "batch": "Fall 2026", "website": "https://acme.example",
         "one_liner": "A"},
        {"slug": "old", "name": "Old", "batch": "Summer 2020", "website": "https://old.example",
         "one_liner": "O"},
    ])
    fake = FakeChangeDetection()
    client = ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))
    assert sync_yc_watches(client, store, small_config).created == ["https://acme.example"]
    again = sync_yc_watches(client, store, small_config)
    assert again.unchanged == ["https://acme.example"] and not again.created
    uuid = next(u for u, w in fake.watches.items() if w["url"] == "https://acme.example")
    assert fake.watches[uuid]["fetch_backend"] == "html_requests"

    report = sync_watches(client, small_config)
    assert "https://acme.example" not in report.paused and "paused" in fake.watches[uuid]
    assert fake.watches[uuid]["paused"] is False

    fake.add_snapshots(uuid, 1000, 2000)  # the fake's diff is "(added) change ..."
    assert collect_web(client, store, small_config) == 1
    [e] = store.query(category="yc")
    assert e.companies == ["yc-acme"] and e.title == "Changed: YC: Acme (Fall 2026)"

    store.set_yc_feed("acme", "https://acme.example/feed.xml", datetime(2026, 10, 24, tzinfo=UTC))
    assert sync_yc_watches(client, store, small_config).paused == ["https://acme.example"]
    assert fake.watches[uuid]["paused"] is True and uuid in fake.watches


def test_trivial_yc_change_advances_cursor(tmp_path, small_config, monkeypatch):
    from test_collectors import FakeChangeDetection

    from ainews.sources.web import collector
    from ainews.sources.web.client import ChangeDetectionClient
    from ainews.sources.web.sync import sync_watches
    from ainews.sources.yc.watches import sync_yc_watches
    from ainews.store import Store

    small_config.yc.enabled, small_config.yc.batches = True, ["fall-2026"]
    store = Store(str(tmp_path / "w.db"))
    store.upsert_yc_companies([
        {"slug": "acme", "name": "Acme", "batch": "Fall 2026", "website": "https://acme.example",
         "one_liner": "A"},
    ])
    fake = FakeChangeDetection()
    client = ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))
    sync_yc_watches(client, store, small_config)
    sync_watches(client, small_config)
    monkeypatch.setattr(client, "difference", lambda u, a, b: "- (c) 2025\n+ (c) 2026")
    yc_uuid = next(u for u, w in fake.watches.items() if w["url"] == "https://acme.example")
    web_uuid = next(u for u, w in fake.watches.items() if w["url"].endswith("/news"))
    fake.add_snapshots(yc_uuid, 1000, 2000)
    fake.add_snapshots(web_uuid, 1000, 2000)
    assert collector.collect_web(client, store, small_config) == 1  # only the configured watch
    assert store.get_cursor(f"web:watch:{yc_uuid}:last_snapshot") == "2000"


def test_yc_refresh_and_first_run(store):
    from ainews.cli import yc_refresh, yc_refresh_first_run

    cfg = yc_config("fall-2026")
    now = datetime(2026, 10, 23, 12, tzinfo=UTC)
    assert yc_refresh_first_run(store, cfg, now) == now  # no company yet: run at start
    # the mock answers 404 for every site, so no company has a feed
    assert yc_refresh(store, cfg, client(BATCHES)) == "2 companies, 0 with a feed"
    assert yc_refresh_first_run(store, cfg, now) == now  # companies, but no recorded success
    store.set_cursor("job:yc.refresh:ok_at", (now - timedelta(days=1)).isoformat())
    assert yc_refresh_first_run(store, cfg, now) == now + timedelta(days=6)
    store.set_cursor("job:yc.refresh:ok_at", (now - timedelta(days=8)).isoformat())
    assert yc_refresh_first_run(store, cfg, now) == now


def test_yc_kept_out_of_digest_and_noted_in_health(store):
    from datetime import date

    from ainews.digest import build_digest
    from ainews.events import Event
    from ainews.health import check
    from ainews.settings import Settings

    cfg = yc_config("fall-2026")
    seen = datetime(2026, 10, 23, 10, tzinfo=UTC)
    for sid, cats in (("yc:1", ["yc"]), ("n:1", ["news"])):
        store.save(Event(source="rss", kind="article", source_id=sid, title=sid,
                         url=f"https://e.example/{sid}", categories=cats,
                         occurred_at=seen, observed_at=seen))
    d = build_digest(store, cfg, date(2026, 10, 23))
    assert [i.lead.title for s in d.sections for i in s.items] == ["n:1"]

    refresh_companies(store, cfg, client(BATCHES))
    store.set_yc_feed("acme", "https://acme.example/feed.xml", seen)
    h = check(store, cfg, Settings(_env_file=None), seen)
    assert "YC: 2 companies, 1 with a feed" in h.notes
    assert not any("YC" in p for p in h.problems)


def test_yc_cli(store, capsys, monkeypatch):
    from ainews.cli import build_parser, cmd_yc_status

    cfg = yc_config("fall-2026")
    refresh_companies(store, cfg, client(BATCHES))
    store.set_yc_feed("acme", "https://acme.example/feed.xml", datetime(2026, 10, 23, tzinfo=UTC))
    assert build_parser().parse_args(["yc", "refresh"]).fn
    settings = type("S", (), {"ainews_db_path": store.path})()
    assert cmd_yc_status(settings, cfg, None) == 0
    # without changedetection the watches are not counted, not guessed from the company list
    out = capsys.readouterr().out
    assert "2 companies, 1 with a feed, watches unknown" in out and "watched" not in out


def test_relative_feed_link_after_a_redirect():
    from ainews.sources.yc.feeds import discover_feed

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return httpx.Response(301, headers={"location": "https://r.example/en/"})
        if req.url.path == "/en/":
            return httpx.Response(
                200, text='<link rel="alternate" type="application/rss+xml" href="updates.rss">'
            )
        if req.url.path == "/en/updates.rss":
            return httpx.Response(200, text=FEED)
        return httpx.Response(404)

    c = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    assert discover_feed(c, "https://r.example/") == "https://r.example/en/updates.rss"


def test_yc_feed_event_names_only_its_company(tmp_path, small_config):
    from ainews.sources.yc.feeds import collect_yc_feeds
    from ainews.store import Store

    small_config.yc.enabled, small_config.yc.batches = True, ["fall-2026"]
    now = datetime(2026, 10, 23, 12, tzinfo=UTC)
    store = Store(str(tmp_path / "y.db"))
    store.upsert_yc_companies([
        {"slug": "acme", "name": "Acme", "batch": "Fall 2026", "website": "https://acme.example",
         "one_liner": "A"},
    ])
    store.set_yc_feed("acme", "https://acme.example/feeds/a.xml", now)
    feed = FEED.replace("Acme ships", "Acme integrates Claude")
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=feed)))
    assert collect_yc_feeds(store, small_config, c, now) == 1
    [e] = store.query(category="yc")
    assert e.companies == ["yc-acme"]


def _yc_watch_setup(tmp_path, small_config, slugs_sites):
    from test_collectors import FakeChangeDetection

    from ainews.sources.web.client import ChangeDetectionClient
    from ainews.store import Store

    small_config.yc.enabled, small_config.yc.batches = True, ["fall-2026"]
    store = Store(str(tmp_path / "w.db"))
    store.upsert_yc_companies([
        {"slug": slug, "name": slug.title(), "batch": "Fall 2026", "website": site,
         "one_liner": "A"}
        for slug, site in slugs_sites
    ])
    fake = FakeChangeDetection()
    return store, fake, ChangeDetectionClient("http://cd", "k", transport=httpx.MockTransport(fake))


def test_yc_watch_on_a_configured_page_keeps_its_yc_tags(tmp_path, small_config):
    from ainews.sources.web.collector import collect_web
    from ainews.sources.yc.watches import sync_yc_watches

    store, fake, client = _yc_watch_setup(
        tmp_path, small_config, [("acme", "https://example.com/news")]
    )
    sync_yc_watches(client, store, small_config)
    [uuid] = fake.watches
    fake.add_snapshots(uuid, 1000, 2000)
    assert collect_web(client, store, small_config) == 1
    [e] = store.query(category="yc")
    assert e.companies == ["yc-acme"]


def test_trivial_yc_change_judged_before_truncation(tmp_path, small_config, monkeypatch):
    from ainews.sources.web.collector import collect_web
    from ainews.sources.yc.watches import sync_yc_watches

    store, fake, client = _yc_watch_setup(tmp_path, small_config, [("acme", "https://a.example")])
    small_config.web.max_diff_chars = 20
    sync_yc_watches(client, store, small_config)
    monkeypatch.setattr(client, "difference", lambda u, a, b: "- (c) 2025\n+ (c) 2026\n" * 3)
    [uuid] = fake.watches
    fake.add_snapshots(uuid, 1000, 2000)
    assert collect_web(client, store, small_config) == 0


def test_companies_sharing_a_homepage_get_a_watch_each(tmp_path, small_config):
    from ainews.cli import yc_watched
    from ainews.sources.yc.watches import sync_yc_watches

    shared = "https://shared.example"
    store, fake, client = _yc_watch_setup(tmp_path, small_config, [("a", shared), ("b", shared)])
    assert sync_yc_watches(client, store, small_config).created == [shared, shared]
    again = sync_yc_watches(client, store, small_config)
    assert again.unchanged == [shared, shared] and not again.created
    assert yc_watched(client, small_config) == 2
    store.set_yc_feed("a", f"{shared}/feed.xml", datetime(2026, 10, 24, tzinfo=UTC))
    assert sync_yc_watches(client, store, small_config).paused == [shared]
    assert yc_watched(client, small_config) == 1

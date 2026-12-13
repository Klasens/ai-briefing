from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from ainews.cli import build_parser
from ainews.config import MonitoringConfig
from ainews.sources.rss.collector import RssCollector, strip_html

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)
X = {"enabled": False, "thresholds": {"min_likes": 1}}


def config(*feeds, **rss) -> MonitoringConfig:
    return MonitoringConfig.model_validate(
        {
            "companies": [{"id": "co", "name": "Co", "keywords": ["Co"]}],
            "x": X,
            "web": {"enabled": False},
            "rss": {"feeds": list(feeds), **rss},
        }
    )


def feed(id_, url, **extra):
    return {"id": id_, "name": id_, "url": url, "category": "news", "priority": 2, **extra}


class Server:
    """Serves fixture bodies by host; remembers the requests it saw."""

    def __init__(self, bodies: dict[str, str]):
        self.bodies = bodies
        self.requests: list[httpx.Request] = []
        self.etag: str | None = None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        body = self.bodies.get(req.url.host)
        if body is None:
            return httpx.Response(500, text="boom")
        headers = {"ETag": self.etag} if self.etag else {}
        if self.etag and req.headers.get("if-none-match") == self.etag:
            return httpx.Response(304)
        return httpx.Response(200, text=body, headers=headers)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def by_title(store, title):
    return [e for e in store.query(source="rss", limit=100) if e.title == title]


def test_rss2_first_fetch_keeps_the_backfill_window_and_undated(store):
    server = Server({"co.example": fixture("rss2.xml")})
    cfg = config(feed("co", "https://co.example/feed", company="co", category="announcements"))
    res = RssCollector(store, cfg, client=server.client()).collect(now=NOW)
    assert (res.new, res.seen, res.errors) == (3, 0, {})
    assert by_title(store, "Ancient history") == []
    (undated,) = by_title(store, "Undated note")
    assert undated.occurred_at == NOW
    assert undated.source_id == "co:https://co.example/news/undated"
    (nine,) = by_title(store, "Co ships Model Nine")
    assert nine.source_id == "co:g1"
    assert nine.text == "Hello world"
    assert nine.canonical_url == "https://co.example/news/nine"
    assert nine.observed_at == NOW
    assert nine.categories == ["announcements"]
    assert set(nine.tags) == {"feed:co", "priority:2"}
    assert nine.raw["title"] == "Co ships Model Nine"
    (garden,) = by_title(store, "A garden party")
    assert garden.occurred_at == datetime(2026, 10, 16, 16, 0, tzinfo=UTC)  # stored in UTC
    assert garden.companies == ["co"]  # the feed's company, though the title doesn't say Co


def test_atom_entry_and_company_from_title(store):
    server = Server({"blog.example": fixture("atom.xml")})
    cfg = config(feed("blog", "https://blog.example/atom", category="analysis"))
    RssCollector(store, cfg, client=server.client()).collect(now=NOW)
    (post,) = store.query(source="rss")
    assert post.companies == ["co"]
    assert post.author == "Ada"
    assert post.text == "A long read."
    assert post.occurred_at == datetime(2026, 10, 17, 11, 0, tzinfo=UTC)


def test_hnrss_metrics_comments_and_required_keywords(store):
    server = Server({"hnrss.org": fixture("hnrss.xml")})
    cfg = config(feed("hn", "https://hnrss.org/newest?points=150", require_keywords=["model"]))
    res = RssCollector(store, cfg, client=server.client()).collect(now=NOW)
    assert res.new == 1  # gardening has no required keyword
    (ev,) = store.query(source="rss")
    assert ev.url == "https://co.example/news/nine"
    assert ev.metrics == {"points": 412, "comments": 97}
    assert ev.raw["comments_url"] == "https://news.ycombinator.com/item?id=1"


def test_points_are_only_parsed_for_hnrss(store):
    server = Server({"other.example": fixture("hnrss.xml")})
    cfg = config(feed("other", "https://other.example/rss"))
    RssCollector(store, cfg, client=server.client()).collect(now=NOW)
    assert all(e.metrics == {} for e in store.query(source="rss"))


def test_due_conditional_get_and_304(store):
    server = Server({"co.example": fixture("rss2.xml")})
    server.etag = '"v1"'
    cfg = config(feed("co", "https://co.example/feed", interval="30m"))
    col = RssCollector(store, cfg, client=server.client())
    col.collect(now=NOW)
    assert "if-none-match" not in server.requests[0].headers
    assert col.collect(now=NOW + timedelta(minutes=29)).not_modified == 0
    assert len(server.requests) == 1  # not due: no request at all
    res = col.collect(now=NOW + timedelta(minutes=30))
    assert (res.new, res.not_modified) == (0, 1)
    assert server.requests[1].headers["if-none-match"] == '"v1"'
    server.etag = None  # the feed changed; it answers 200 again
    res = col.collect(now=NOW + timedelta(minutes=31), force=True)
    assert (res.new, res.seen) == (0, 3)


def test_same_link_new_guid_is_the_same_article(store):
    body = fixture("rss2.xml")
    server = Server({"co.example": body})
    cfg = config(feed("co", "https://co.example/feed"))
    col = RssCollector(store, cfg, client=server.client())
    col.collect(now=NOW)
    server.bodies["co.example"] = body.replace("<guid>g1</guid>", "<guid>g1-new</guid>")
    res = col.collect(now=NOW + timedelta(hours=2))
    assert (res.new, res.seen) == (0, 3)
    assert store.count() == 3


def test_later_fetches_keep_new_entries_but_not_ones_declined_at_first(store):
    body = fixture("rss2.xml")
    server = Server({"co.example": body})
    col = RssCollector(store, config(feed("co", "https://co.example/feed")), client=server.client())
    col.collect(now=NOW)
    late = """<item><title>Late</title><link>https://co.example/news/late</link>
<pubDate>Thu, 15 Oct 2026 12:00:00 +0000</pubDate></item></channel>"""
    server.bodies["co.example"] = body.replace("</channel>", late)
    res = col.collect(now=NOW + timedelta(days=5))
    assert res.new == 1  # older than backfill from now, but after the first fetch's window
    assert by_title(store, "Ancient history") == []


def test_one_bad_feed_does_not_stop_the_run_and_waits_its_interval(store, caplog):
    server = Server({"co.example": fixture("rss2.xml"), "junk.example": "<html>not a feed"})
    cfg = config(
        feed("bad", "https://bad.example/rss"),
        feed("junk", "https://junk.example/rss"),
        feed("co", "https://co.example/feed"),
    )
    col = RssCollector(store, cfg, client=server.client())
    res = col.collect(now=NOW)
    assert set(res.errors) == {"bad", "junk"}
    assert "500" in res.errors["bad"]
    assert res.new == 3
    # the pages do not show it: the worker's log does
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("rss feed bad failed" in m and "500" in m for m in warned)
    assert any("rss feed junk failed" in m for m in warned)
    assert col.collect(now=NOW + timedelta(minutes=5)).errors == {}  # not retried at once
    assert set(col.collect(now=NOW + timedelta(hours=1)).errors) == {"bad", "junk"}


def test_timeout_is_an_error(store):
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    res = RssCollector(store, config(feed("a", "https://a.example/")), client=client).collect(
        now=NOW
    )
    assert "ReadTimeout" in res.errors["a"]


def test_feed_selection(store):
    server = Server({"co.example": fixture("rss2.xml"), "blog.example": fixture("atom.xml")})
    cfg = config(feed("co", "https://co.example/feed"), feed("blog", "https://blog.example/a"))
    res = RssCollector(store, cfg, client=server.client()).collect(now=NOW, feeds=["blog"])
    assert res.new == 1
    assert [r.url.host for r in server.requests] == ["blog.example"]


def test_strip_html():
    assert strip_html("<p>a &amp; <b>b</b></p><p>c</p>") == "a & b c"


@pytest.mark.parametrize(
    "rss, companies, pages",
    [
        ({"feeds": [feed("a", "https://a.example/1"), feed("a", "https://a.example/2")]}, [], []),
        ({"feeds": [feed("a", "https://a.example/1", company="nope")]}, [], []),
        (
            {"feeds": [feed("a", "https://www.a.example/rss/?utm_source=x")]},
            [{"id": "a", "name": "A"}],
            [{"url": "https://a.example/rss", "category": "news"}],
        ),
        ({"feeds": [feed("a", "https://a.example/1", priority=4)]}, [], []),
        ({"feeds": [feed("a", "https://a.example/1", colour="red")]}, [], []),
    ],
)
def test_config_rejects(rss, companies, pages):
    if pages:
        companies[0]["pages"] = pages
    with pytest.raises(ValidationError):
        MonitoringConfig.model_validate({"x": X, "companies": companies, "rss": rss})


def test_config_defaults():
    rss = MonitoringConfig.model_validate({"x": X}).rss
    assert rss.enabled and rss.feeds == []
    assert rss.default_interval == timedelta(hours=1) and rss.backfill == timedelta(days=3)


def test_cli_rss_collect_arguments():
    args = build_parser().parse_args(["rss", "collect", "--force", "--feed", "a", "b"])
    assert args.force and args.feed == ["a", "b"]


def test_a_well_formed_html_page_is_an_error_not_a_fetch(store):
    html = "<!DOCTYPE html><html><head><title>Error</title></head><body><p>Gone</p></body></html>"
    server = Server({"html.example": html})
    col = RssCollector(store, config(feed("h", "https://html.example/rss")), client=server.client())
    res = col.collect(now=NOW)
    assert set(res.errors) == {"h"} and "not a feed" in res.errors["h"]
    assert store.get_cursor("rss:h:fetched_at") is None


def test_required_keyword_beyond_the_stored_text_still_counts(store):
    summary = "x " * 1500 + "a new model"
    body = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>L</title>
<item><title>Long</title><link>https://long.example/1</link><guid>l1</guid>
<description>{summary}</description></item></channel></rss>"""
    server = Server({"long.example": body})
    cfg = config(feed("l", "https://long.example/rss", require_keywords=["model"]))
    assert RssCollector(store, cfg, client=server.client()).collect(now=NOW).new == 1
    assert "model" not in by_title(store, "Long")[0].text

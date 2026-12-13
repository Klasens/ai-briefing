"""The reading pages, served over a temporary store: News, Posts, past days and the Archive."""

import sqlite3
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from ainews.config import MonitoringConfig
from ainews.digest import build_digest
from ainews.events import Event
from ainews.notify import LAST_SENT_CURSOR
from ainews.reader.app import _compact, _gist, create_app
from ainews.settings import Settings
from ainews.store import Store

CUT = datetime(2026, 10, 17, 7, 15, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)

CFG = MonitoringConfig.model_validate(
    {
        "x": {"enabled": False, "thresholds": {"min_likes": 1}},
        "web": {"enabled": False},
        "yc": {"batches": ["fall-2026"]},
        "companies": [{"id": "co", "name": "Co"}, {"id": "zed", "name": "Zed Labs"}],
        "rss": {
            "feeds": [
                {"id": "co", "name": "Co Blog", "url": "https://co.example/f", "company": "co",
                 "category": "announcements", "priority": 1},
                {"id": "hn", "name": "Hacker News", "url": "https://hn.example/f",
                 "category": "community", "priority": 2},
                {"id": "press", "name": "Press", "url": "https://press.example/f",
                 "category": "news", "priority": 2},
            ]
        },
    }
)
SETTINGS = Settings(_env_file=None, ntfy_url="http://ntfy.test", ntfy_topic="news")


def _event(src, kind, sid, url, title, hours, tags=(), cats=(), comps=(), **kw) -> Event:
    at = CUT - timedelta(hours=hours)
    return Event(source=src, kind=kind, source_id=sid, url=url, title=title, tags=list(tags),
                 categories=list(cats), companies=list(comps), occurred_at=at, observed_at=at,
                 **kw)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "reader.db"
    with Store(path) as st:
        st.save(_event("rss", "article", "co:1", "https://co.example/n/nine",
                       "Co ships <Nine>", 5, ["feed:co", "priority:1"], ["announcements"], ["co"]))
        st.save(_event("rss", "article", "hn:1", "https://co.example/n/nine?utm_source=hn",
                       "Co ships Nine", 4, ["feed:hn", "priority:2"], ["community"],
                       metrics={"points": 412}))
        st.save(_event("rss", "article", "press:1", "https://press.example/a", "Press piece", 3,
                       ["feed:press", "priority:2"], ["news"], ["zed"],
                       text="What  the <press> said."))
        st.save(_event("web", "page_changed", "w:1", "https://co.example/legal",
                       "Changed: Co AUP", 2, [], ["policy"], ["co"],
                       text="- old\n+ new <b>\n\n+ more\n"))
        st.save(_event("x", "viral_post", "9", "https://x.com/u/status/9", "@u: Big news", 1,
                       ["agents"], [], ["co"], text="Big news\nand the rest", author="u",
                       metrics={"like_count": 15234, "retweet_count": 10}))
        build_digest(st, CFG, date(2026, 10, 17))
    return path


@pytest.fixture
def client(db):
    return TestClient(create_app(db_path=db, config=CFG, settings=SETTINGS))


def test_news_shows_the_latest_digest_escaped(client):
    r = client.get("/news")
    assert r.status_code == 200
    html = r.text
    assert 'href="https://co.example/n/nine" target="_blank" rel="noopener"' in html
    assert "Co ships &lt;Nine&gt;" in html and "<Nine>" not in html
    assert "also on Hacker News · 412 points" in html
    assert "Co ships Nine</a>" not in html  # the HN copy is folded into the lead
    assert "Changed: Co AUP" not in html and "+ new" not in html  # page changes are on Changes
    for heading in ("Announcements", "News"):
        assert heading in html
    assert "Page changes" not in html
    assert "Analysis" not in html  # empty sections are not shown
    assert "On X" not in html and "@u: Big news" not in html  # X posts have their own tab
    posts = client.get("/posts?day=2026-10-17").text
    assert "15k likes" in posts and "and the rest" in posts and "Big news\nand" not in posts
    assert 'name="viewport"' in html and "<script" not in html


def test_news_without_a_digest_points_to_posts(tmp_path):
    with Store(tmp_path / "empty.db"):
        pass
    c = TestClient(create_app(db_path=tmp_path / "empty.db", config=CFG, settings=SETTINGS))
    r = c.get("/news")
    assert r.status_code == 200 and "No digest" in r.text and 'href="/posts"' in r.text
    assert c.get("/archive").status_code == 200
    _assert_health(c.get("/healthz").json(), events=0, digests=0)


def test_reader_works_before_the_store_exists(tmp_path):
    c = TestClient(create_app(db_path=tmp_path / "missing.db", config=CFG, settings=SETTINGS))
    assert c.get("/").status_code == 200
    assert c.get("/latest").status_code == 200
    assert c.get("/healthz").json()["events"] == 0


def test_past_digest_and_404(client):
    assert client.get("/digest/2026-10-17").status_code == 200
    r = client.get("/digest/2026-10-16")
    assert r.status_code == 404 and "No digest for 2026-10-16" in r.text
    assert client.get("/digest/not-a-date").status_code == 404


def test_old_lists_land_on_news(client):
    for old in ("/latest", "/latest?source=x"):
        r = client.get(old, follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == "/news", old
    assert client.get("/news?page=2", follow_redirects=False).status_code == 200


def test_articles_show_their_excerpt_escaped(client):
    for page in ("/news",):
        html = client.get(page).text
        assert '<p class="excerpt">What the &lt;press&gt; said.</p>' in html
        assert html.count('class="excerpt"') == 1


def test_archive_and_healthz(client):
    r = client.get("/archive")
    assert 'href="/digest/2026-10-17"' in r.text and "4 items" in r.text
    _assert_health(client.get("/healthz").json(), events=5, digests=1)


def test_healthz_reports_the_revision_it_runs(db):
    built = Settings(_env_file=None, ainews_revision="0123abcd")
    body = TestClient(create_app(db_path=db, config=CFG, settings=built)).get("/healthz").json()
    assert body["revision"] == "0123abcd"
    plain = TestClient(create_app(db_path=db, config=CFG, settings=Settings(_env_file=None)))
    assert plain.get("/healthz").json()["revision"] == "unknown"


def _assert_health(body, events, digests):
    """The counts are exact; whether today's digest is due yet depends on the clock."""
    assert (body["events"], body["digests"]) == (events, digests)
    assert body["status"] == ("degraded" if body["problems"] else "ok")
    assert isinstance(body["notes"], list)


def _today_db(path, **cursors):
    """A store whose digest and push for today are done, so nothing is due."""
    today = datetime.now(ZoneInfo(CFG.digest.timezone)).date()
    with Store(path) as st:
        build_digest(st, CFG, today)
        st.set_cursor(LAST_SENT_CURSOR, today.isoformat())
        for name, value in cursors.items():
            st.set_cursor(name, value)
    return path


def test_healthy_pages_have_no_status_block(tmp_path):
    c = TestClient(create_app(_today_db(tmp_path / "ok.db"), CFG, SETTINGS))
    for path in ("/", "/posts", "/archive", "/digest/1999-01-01"):
        assert 'class="status"' not in c.get(path).text, path
    body = c.get("/healthz").json()
    assert body["status"] == "ok" and body["problems"] == [] and body["notes"] == []


def test_problems_stay_off_the_pages_and_reach_healthz(tmp_path):
    db = _today_db(tmp_path / "bad.db", **{
        "rss:hn:failing_since": "2026-10-22T12:00:00+00:00",
        "rss:hn:error": "HTTPStatusError: 503 <Service>",
    })
    c = TestClient(create_app(db, CFG, SETTINGS))
    for path in ("/", "/news", "/posts", "/archive", "/digest/1999-01-01"):
        html = c.get(path).text
        assert "failing since" not in html and "503" not in html, path  # off the pages
        assert "Not working" not in html and 'class="status"' not in html, path
    r = c.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "degraded" and len(body["problems"]) == 1
    assert body["problems"][0].startswith("feed Hacker News failing since")


def test_push_not_configured_is_a_problem_and_missing_keys_are_notes(tmp_path):
    cfg = CFG.model_copy(update={"web": CFG.web.model_copy(update={"enabled": True})})
    c = TestClient(create_app(_today_db(tmp_path / "n.db"), cfg, Settings(_env_file=None)))
    body = c.get("/healthz").json()
    assert body["status"] == "degraded"
    assert any("push not configured" in p for p in body["problems"])
    assert any("CHANGEDETECTION_API_KEY" in n for n in body["notes"])
    html = c.get("/").text
    assert "push not configured" not in html and "CHANGEDETECTION_API_KEY" not in html


def test_reader_writes_nothing_while_checking(tmp_path):
    db = _today_db(tmp_path / "w.db", **{"job:collect_rss:failed_at": "2026-10-22T12:00:00+00:00"})
    before = db.read_bytes()
    c = TestClient(create_app(db, CFG, SETTINGS))
    for path in ("/", "/posts", "/archive", "/healthz"):
        c.get(path)
    assert db.read_bytes() == before


def test_stylesheet_is_local_and_has_a_dark_scheme(client):
    r = client.get("/style.css")
    assert r.status_code == 200 and "prefers-color-scheme" in r.text
    html = client.get("/").text.lower()
    for bad in ("cdn.", "googleapis", "unpkg", "fonts.", "<script"):
        assert bad not in html, bad


def test_readonly_store_refuses_writes(db):
    ro = Store(db, readonly=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.conn.execute("DELETE FROM events")
    assert ro.count() == 5
    ro.close()


def test_compact_counts():
    assert [_compact(n) for n in (7, 999, 1000, 1234, 9960, 15234)] == [
        "7", "999", "1k", "1.2k", "10k", "15k"]


def test_each_day_has_news_and_posts_tabs(client):
    nav = client.get("/news").text
    assert '<a href="/news" aria-current="page">News</a>' in nav
    assert '<a href="/posts">Posts</a>' in nav
    assert '<a href="/">Home</a>' in nav
    assert "/latest" not in nav and "chip" not in nav
    past = client.get("/digest/2026-10-17").text
    assert 'href="/posts?day=2026-10-17">Posts</a>' in past  # the tabs stay on that day
    on_posts = client.get("/posts?day=2026-10-17").text
    assert '<a href="/digest/2026-10-17">News</a>' in on_posts
    archive = client.get("/archive").text
    assert 'href="/digest/2026-10-17">News</a>' in archive
    assert 'href="/posts?day=2026-10-17">Posts</a>' in archive


def test_posts_shows_a_day_most_liked_first(tmp_path):
    path = tmp_path / "posts.db"
    seen = CUT - timedelta(minutes=10)  # 07:05 New York, the morning's sweep
    with Store(path) as st:
        for sid, likes in (("1", 1200), ("2", 90000), ("3", 5000)):
            st.save(Event(source="x", kind="viral_post", source_id=sid,
                          url=f"https://x.com/u/status/{sid}", title=f"@u: post {sid} a &amp; b",
                          author="u", occurred_at=seen - timedelta(hours=5), observed_at=seen,
                          metrics={"like_count": likes, "retweet_count": 0}))
        st.save(_event("rss", "article", "press:9", "https://press.example/z", "Feed story", 1,
                       ["feed:press"], ["news"]))
    c = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS))
    r = c.get("/posts?day=2026-10-17")
    assert r.status_code == 200 and "Saturday 17 October" in r.text and "3 posts" in r.text
    t = r.text
    assert t.index("post 2") < t.index("post 3") < t.index("post 1")
    assert "Feed story" not in t
    assert 'href="/posts?day=2026-10-16"' in t
    assert "post 2 a &amp; b" in t and "&amp;amp;" not in t  # X's entities shown once
    empty = c.get("/posts?day=2026-10-10").text
    assert "0 posts" in empty and "Nothing here yet" in empty



def test_page_changes_show_removed_red_and_added_green(client):
    t = client.get("/changes?day=2026-10-17").text
    assert '<span class="del">- old</span>' in t
    assert '<span class="add">+ new &lt;b&gt;</span>' in t and "<b>" not in t  # still escaped
    css = client.get("/style.css").text
    assert "--del:" in css and "--add:" in css and ".diff .del" in css


def _yc_db(path, seen):
    with Store(path) as st:
        st.upsert_yc_companies([{"slug": "acme", "name": "Acme", "batch": "Fall 2026",
                                 "website": "https://acme.example", "one_liner": "Rockets"}])
        st.save(Event(source="rss", kind="article", source_id="hn:9",
                      title="Launch HN: Acme (YC F26) – Rockets for ants",
                      url="https://news.ycombinator.com/item?id=9", categories=["yc"],
                      tags=["feed:yc-launches"], occurred_at=seen, observed_at=seen))
        st.save(Event(source="rss", kind="article", source_id="hn:8",
                      title="Launch HN: Oldco (YC S22) – From an older batch",
                      url="https://news.ycombinator.com/item?id=8", categories=["yc"],
                      tags=["feed:yc-launches"], occurred_at=seen, observed_at=seen))
        for n in (1, 2):
            at = seen + timedelta(minutes=n)
            st.save(Event(source="rss", kind="article", source_id=f"acme:{n}",
                          url=f"https://acme.example/b/{n}", title=f"Acme post {n}",
                          categories=["yc"], companies=["yc-acme"], tags=["yc", "feed:yc-acme"],
                          occurred_at=at, observed_at=at))
        st.save(Event(source="rss", kind="article", source_id="yb:1", title="YC blog post",
                      url="https://www.ycombinator.com/blog/x", categories=["yc"],
                      tags=["feed:yc-blog"], occurred_at=seen, observed_at=seen))
        st.save(_event("rss", "article", "press:9", "https://press.example/z", "Not YC", 1,
                       ["feed:press"], ["news"]))


def test_yc_tab_shows_a_day_in_sections(tmp_path):
    path = tmp_path / "yc.db"
    _yc_db(path, CUT - timedelta(minutes=30))
    c = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS))
    t = c.get("/yc?day=2026-10-17").text
    assert "Saturday 17 October 2026" in t and "<h1>YC</h1>" in t  # the dateline, the tab
    assert t.index("Launches") < t.index("Launch HN: Acme") < t.index("Company posts")
    assert t.index("Acme post 2") < t.index("Acme post 1")  # newest first
    assert "YC blog post" in t and "Site changes" not in t  # empty sections are left out
    assert "Not YC" not in t
    assert "Acme · Fall 2026 · Rockets" in t and "yc-acme" not in t
    assert "Oldco" not in t  # Launch HN from a batch that is not configured is left out
    launches = t[t.index("Launches"):t.index("Company posts")]
    assert "Acme · Fall 2026 · Rockets" in launches  # the launch is linked to its company
    assert 'href="/yc?day=2026-10-16"' in t and 'href="/yc?day=2026-10-18"' in t
    assert '<a href="/digest/2026-10-17">News</a>' in t  # the tabs stay on that day
    empty = c.get("/yc?day=2026-10-10").text
    assert "Nothing here yet" in empty and "Launches" not in empty


def test_yc_tab_without_a_day_finds_the_last_week(tmp_path):
    path = tmp_path / "yc.db"
    _yc_db(path, datetime.now(UTC) - timedelta(days=3))
    t = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS)).get("/yc").text
    assert "Launch HN: Acme" in t and 'aria-current="page">YC</a>' in t


def test_archive_links_the_yc_day(client):
    assert 'href="/yc?day=2026-10-17">YC</a>' in client.get("/archive").text
    assert 'href="/yc?day=2026-10-17">YC</a>' in client.get("/digest/2026-10-17").text


def test_page_changes_in_changedetection_format_are_coloured(tmp_path):
    path = str(tmp_path / "d.db")
    real = ("(added)                   + Scheduled automations\n"
            "(changed)               Deprecations\n(into)                 Deprecations\n"
            "(removed)                   Copy Page <b>")
    with Store(path) as st:
        st.save(_event("web", "page_changed", "w:9", "https://acme.example", "Changed: YC: Acme", 1,
                       cats=["yc"], comps=["yc-acme"], text=real))
    c = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS))
    t = c.get("/yc?day=2026-10-17").text
    assert '<span class="add">+ + Scheduled automations</span>' in t
    assert '<span class="del">- Deprecations</span>' in t
    assert '<span class="add">+ Deprecations</span>' in t
    assert '<span class="del">- Copy Page &lt;b&gt;</span>' in t
    assert "(added)" not in t and "(into)" not in t and "(changed)" not in t


def test_plain_diff_lines_keep_their_spacing(tmp_path):
    path = str(tmp_path / "d.db")
    with Store(path) as st:
        st.save(_event("web", "page_changed", "w:9", "https://acme.example", "Changed: YC: Acme", 1,
                       cats=["yc"], comps=["yc-acme"], text="-old\n+    indented"))
    t = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS)).get(
        "/yc?day=2026-10-17").text
    assert '<span class="del">-old</span>' in t
    assert '<span class="add">+    indented</span>' in t


def test_changes_tab_shows_watched_pages_not_yc_homepages(tmp_path):
    path = tmp_path / "changes.db"
    seen = CUT - timedelta(minutes=20)
    with Store(path) as st:
        st.save(_event("web", "page_changed", "w:1", "https://co.example/pricing",
                       "Changed: Co pricing", 0.3, [], ["pricing"], ["co"], text="- $10\n+ $12"))
        st.save(Event(source="web", kind="page_changed", source_id="w:2", url="https://acme.example",
                      title="Changed: YC: Acme (Fall 2026)", text="- a\n+ b", categories=["yc"],
                      companies=["yc-acme"], occurred_at=seen, observed_at=seen))
    c = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS))
    t = c.get("/changes?day=2026-10-17").text
    assert "Saturday 17 October 2026" in t and "<h1>Changes</h1>" in t
    assert "1 watched page changed" in t
    assert "Changed: Co pricing" in t and '<span class="add">+ $12</span>' in t
    assert "Acme" not in t  # YC homepages stay on the YC tab
    assert 'aria-current="page">Changes</a>' in t
    assert '<a href="/digest/2026-10-17">News</a>' in t  # the tabs stay on that day


def test_archive_links_the_changes_day(client):
    assert 'href="/changes?day=2026-10-17">Changes</a>' in client.get("/archive").text



def _ids(db) -> dict[str, str]:
    with Store(db) as st:
        return dict(st.conn.execute("SELECT source_id, id FROM events").fetchall())


def test_home_shows_the_brief_with_its_sources(db, client):
    ids = _ids(db)
    with Store(db) as st:
        st.save_brief("2026-10-17", {
            "top": [{"headline": "Co ships <Nine>", "summary": "Nine is out.",
                     "why": "**You** use it.", "item_ids": [ids["co:1"], ids["hn:1"], "gone"]}],
            "glance": [{"text": "A press piece.", "item_ids": [ids["press:1"]]}],
            "changes": [{"text": "Co's AUP has a new clause.", "item_ids": [ids["w:1"]]}],
            "x": [{"text": "A big post.", "item_ids": [ids["9"]]}],
            "yc": [],
        }, "deepseek-flash", 5)
    html = client.get("/").text
    assert "Saturday 17 October" in html and "About a three-minute read" in html
    assert '<h1 class="lead__headline">Co ships &lt;Nine&gt;</h1>' in html  # the lead
    assert '<p class="lead__summary">Nine is out.</p>' in html
    assert "<strong>Why it matters:</strong> **You** use it." in html  # no Markdown is run
    link = '<a href="https://co.example/n/nine" target="_blank" rel="noopener">'
    assert link + "Co ships &lt;Nine&gt;</a>" in html
    assert '<span class="src">Co Blog</span>' in html
    assert '<span class="src">Hacker News</span>' in html
    assert "gone" not in html  # an id the store does not have is not linked
    assert "Worth a glance" in html and '<span class="src">Press</span>' in html
    assert "Quiet changes" in html and 'href="/changes?day=2026-10-17">Changes</a>' in html
    assert 'href="https://co.example/legal"' in html
    assert "From X" in html and '<span class="src">@u</span>' in html
    assert "From YC" not in html  # an empty section is left out
    # the brief's headline, its source link, and the day's News below the brief
    assert client.get("/brief/2026-10-17").text.count("Co ships &lt;Nine&gt;") == 3
    archive = client.get("/archive").text
    assert archive.index('href="/brief/2026-10-17">Home</a>') < archive.index(
        'href="/digest/2026-10-17">News</a>')


def test_home_says_when_there_is_no_brief_or_it_failed(db, client):
    r = client.get("/")
    assert r.status_code == 200 and "No brief yet" in r.text and 'href="/news"' in r.text
    assert '<a href="/" aria-current="page">Home</a>' in r.text
    r = client.get("/brief/2026-10-16")
    assert r.status_code == 404 and "No brief for Friday 16 October" in r.text
    assert '<a href="/brief/2026-10-16" aria-current="page">Home</a>' in r.text
    assert '<a href="/digest/2026-10-16">News</a>' in r.text
    assert client.get("/brief/not-a-date").status_code == 404
    with Store(db) as st:
        st.save_brief("2026-10-17", None, "deepseek-flash", 5, "APIError: overloaded <503>")
    r = client.get("/brief/2026-10-17")
    assert r.status_code == 200
    assert "could not be built: APIError: overloaded &lt;503&gt;." in r.text
    assert "No brief yet" in client.get("/").text  # Home shows only a brief that was built
    assert 'href="/brief/2026-10-17">Home</a>' in client.get("/archive").text


def test_an_empty_brief_says_nothing_stood_out(db, client):
    with Store(db) as st:
        st.save_brief("2026-10-17", {"top": [], "glance": [], "changes": [], "x": [], "yc": []},
                      "deepseek-flash", 0)
    html = client.get("/").text
    assert "Nothing stood out" in html and "Top stories" not in html


def _paper(n, upvotes, listed, **kw) -> Event:
    sid = f"2610.{n:05d}"
    return Event(source="papers", kind="paper", source_id=sid,
                 url=f"https://huggingface.co/papers/{sid}", title=f"Paper {n} <i>",
                 text=f"Paper {n} finds a <thing>. Then the details.", categories=["paper"],
                 tags=["paper"], metrics={"upvotes": upvotes, "comments": 1},
                 raw={"arxiv_id": sid, "project_page": None, "authors": []},
                 occurred_at=listed, observed_at=listed, **kw)


def test_home_shows_the_research_section_after_the_glance(db, client):
    ids = _ids(db)
    with Store(db) as st:
        p = _paper(1, 40, CUT - timedelta(hours=2), author="Lab One")
        st.save(p)
        st.save_brief("2026-10-17", {
            "top": [], "changes": [], "x": [], "yc": [],
            "glance": [{"text": "A press piece.", "item_ids": [ids["press:1"]]}],
            "research": [{"text": "It finds a thing.", "item_ids": [p.id, ids["co:1"]]}],
        }, "deepseek-flash", 2)
    html = client.get("/").text
    assert html.index("Worth a glance") < html.index('<h3 class="briefly__head">Research</h3>')
    assert "It finds a thing." in html and '<span class="src">Lab One</span>' in html
    assert f'<a href="{p.url}" target="_blank" rel="noopener">Paper 1 &lt;i&gt;</a>' in html
    assert 'href="https://co.example/n/nine"' in html  # the lab's post about the same work


def _research_db(path, listed):
    with Store(path) as st:
        for n, up in enumerate([3, 50, 20] + [1] * 14):
            st.save(_paper(n, up, listed + timedelta(minutes=n),
                           author="Lab One" if n == 1 else ""))
        st.save(_event("rss", "article", "lab:1", "https://lab.example/r1", "Lab post one", 6,
                       ["feed:lab"], ["research"]))
        st.save(_event("rss", "article", "lab:2", "https://lab.example/r2", "Lab post two", 2,
                       ["feed:lab"], ["research"]))
        st.save(_event("rss", "article", "press:7", "https://press.example/r", "Press story", 2,
                       ["feed:press"], ["news"]))
        build_digest(st, CFG, date(2026, 10, 17))


def test_research_tab_shows_a_day_most_upvoted_first(tmp_path):
    path = tmp_path / "research.db"
    _research_db(path, CUT - timedelta(hours=3))
    c = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS))
    t = c.get("/research?day=2026-10-17").text
    assert "Saturday 17 October 2026" in t and "<h1>Research</h1>" in t
    order = [t.index(f"Paper {n} &lt;i&gt;") for n in (1, 2, 0)]
    assert order == sorted(order)  # most upvoted first
    assert "Lab One · 50 upvotes · 1 comment" in t
    assert " · 3 upvotes · 1 comment" not in t and ">3 upvotes · 1 comment<" in t  # no empty lab
    assert "Paper 1 finds a &lt;thing&gt;." in t and "Then the details" not in t
    assert 'href="https://huggingface.co/papers/2610.00001"' in t
    assert 'href="https://arxiv.org/abs/2610.00001"' in t
    assert 'href="https://arxiv.org/pdf/2610.00001"' in t and ">Project<" not in t
    assert t.count('class="item"') == CFG.papers.show + 2  # fifteen papers, two lab posts
    assert "2 more on Hugging Face" in t
    assert 'href="https://huggingface.co/papers/date/2026-10-17"' in t
    labs = t[t.index("From the labs"):]
    assert labs.index("Lab post two") < labs.index("Lab post one")  # newest first
    assert "Press story" not in t
    assert 'href="/research?day=2026-10-16"' in t and 'href="/research?day=2026-10-18"' in t
    assert '<a href="/digest/2026-10-17">News</a>' in t  # the tabs stay on that day
    news = c.get("/digest/2026-10-17").text
    assert "Press story" in news and "Lab post" not in news and "Paper 1" not in news
    empty = c.get("/research?day=2026-10-10").text
    assert "Nothing here yet" in empty and "From the labs" not in empty


def test_research_tab_with_show_zero_still_links_the_day(tmp_path):
    path = tmp_path / "research.db"
    _research_db(path, CUT - timedelta(hours=3))
    cfg = CFG.model_copy(update={"papers": CFG.papers.model_copy(update={"show": 0})})
    t = TestClient(create_app(db_path=path, config=cfg, settings=SETTINGS)).get(
        "/research?day=2026-10-17").text
    assert "17 more on Hugging Face" in t and "Nothing here yet" not in t
    assert "Paper 1 &lt;i&gt;" not in t and "From the labs" in t


def test_research_tab_without_a_day_finds_the_last_week(tmp_path):
    path = tmp_path / "research.db"
    _research_db(path, datetime.now(UTC) - timedelta(days=3))
    t = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS)).get("/research").text
    assert "Paper 1 &lt;i&gt;" in t and 'aria-current="page">Research</a>' in t


def test_research_sits_after_news_in_the_nav_and_archive(client):
    nav = client.get("/").text
    nav = nav[nav.index('<nav class="sections"'):nav.index("</nav>")]
    assert nav.index("News") < nav.index("Research") < nav.index("Posts")
    assert 'href="/research?day=2026-10-17">Research</a>' in client.get("/digest/2026-10-17").text
    line = client.get("/archive").text
    assert line.index("/digest/2026-10-17") < line.index('href="/research?day=2026-10-17"')


def test_a_gist_is_the_first_sentence_cut_to_240():
    assert _gist("We  study\nthings. Then more.") == "We study things."
    assert _gist("No full stop here") == "No full stop here"
    long = _gist("word " * 100 + ".")
    assert len(long) == 240 and long.endswith("…")


def test_a_paper_with_a_note_shows_it_in_place_of_the_gist(tmp_path):
    path = tmp_path / "research.db"
    _research_db(path, CUT - timedelta(hours=3))
    with Store(path) as st:
        st.save_paper_notes({_paper(1, 50, CUT).id: "They made a <robot> plan faster."}, "m")
    t = TestClient(create_app(db_path=path, config=CFG, settings=SETTINGS)).get(
        "/research?day=2026-10-17").text
    assert '<p class="plain">They made a &lt;robot&gt; plan faster.</p>' in t
    assert "Paper 1 finds a" not in t  # the note replaces the gist
    assert '<p class="excerpt">Paper 2 finds a &lt;thing&gt;.</p>' in t  # no note: the gist
    assert t.count('class="plain"') == 1


# -- the edition bar, Home's overview, the archive's headlines --------------------------------

def _editions(db):
    """Digests on 15 and 17 October (none on the 16th); a brief on the 17th, a failed one on the
    15th."""
    ids = _ids(db)
    with Store(db) as st:
        build_digest(st, CFG, date(2026, 10, 15))
        st.save_brief("2026-10-17", {
            "top": [{"headline": "Co ships <Nine>", "summary": "Nine is out.", "why": "It is.",
                     "item_ids": [ids["co:1"]]}],
            "glance": [], "research": [], "changes": [], "x": [], "yc": [],
        }, "deepseek-flash", 5)
        st.save_brief("2026-10-15", None, "deepseek-flash", 0, "APIError: overloaded")
    return ids


def test_store_lists_edition_days(db):
    _editions(db)
    with Store(db, readonly=True) as st:
        assert st.edition_days() == {
            "2026-10-15": {"digest": True, "brief": True, "built": False},
            "2026-10-17": {"digest": True, "brief": True, "built": True},
        }


def test_news_steps_between_digest_days_and_leaves_the_rest_unlinked(db, client):
    _editions(db)
    t = client.get("/digest/2026-10-17").text
    bar = t[t.index('<nav class="edition"'):t.index("<main>")]
    assert 'href="/digest/2026-10-17" aria-current="date"' in bar
    assert 'href="/digest/2026-10-15" rel="prev"' in bar  # the 16th has no digest: skipped
    assert 'href="/digest/2026-10-16"' not in bar and "Friday 16 October, nothing built" in bar
    assert 'rel="next"' not in bar and 'href="/news">Latest</a>' in bar
    assert "No. 2" in t and "Saturday 17 October 2026" in t
    back = client.get("/digest/2026-10-15").text
    assert 'href="/digest/2026-10-17" rel="next"' in back and "No. 1" in back


def test_day_tabs_link_every_day_in_the_bar(db, client):
    _editions(db)
    bar = client.get("/posts?day=2026-10-17").text
    bar = bar[bar.index('<nav class="edition"'):bar.index("<main>")]
    assert 'href="/posts?day=2026-10-16" rel="prev"' in bar  # a day with no digest is linked
    assert 'href="/posts?day=2026-10-17" aria-current="date"' in bar
    assert 'rel="next"' in bar  # the 17th is in the past, so a later day exists


def test_home_shows_the_rest_of_its_day(db, client):
    _editions(db)
    t = client.get("/brief/2026-10-17").text
    assert t.index('class="lead"') < t.index("In this edition") < t.index("Also in this edition")
    assert '<a href="/digest/2026-10-17">News</a><span>2 stories</span>' in t
    assert '<a href="/posts?day=2026-10-17">Posts</a><span>1 post</span>' in t
    assert '<a href="/changes?day=2026-10-17">Changes</a><span>1 page</span>' in t
    assert 'href="https://press.example/a" target="_blank" rel="noopener">Press piece</a>' in t
    assert "Written by deepseek-flash at" in t and "5 collected items" in t


def test_home_without_a_brief_still_shows_its_day(db, client):
    _editions(db)
    t = client.get("/brief/2026-10-15").text
    assert "could not be built: APIError: overloaded." in t and "notice--failed" in t
    assert "In this edition" in t and 'href="/digest/2026-10-15"' in t


def test_archive_groups_months_with_each_lead_headline(db, client):
    _editions(db)
    t = client.get("/archive").text
    assert "October 2026" in t and "2 editions, newest first." in t
    assert '<a class="archive__lead" href="/brief/2026-10-17">Co ships &lt;Nine&gt;</a>' in t
    assert "The brief could not be built" in t
    assert t.index("2026-10-17") < t.index("2026-10-15")


def test_a_day_at_the_ends_of_the_calendar_is_no_day(client):
    for path in ("/brief/0001-01-01", "/digest/9999-12-31"):
        assert client.get(path).status_code == 404, path
    for tab in ("posts", "yc", "research", "changes"):
        for day in ("0001-01-01", "9999-12-31"):
            assert client.get(f"/{tab}?day={day}").status_code == 200, (tab, day)


def test_home_links_news_only_when_its_day_has_a_digest(db, client):
    ids = _ids(db)
    with Store(db) as st:
        st.save_brief("2026-10-18", {
            "top": [{"headline": "H", "summary": "S", "why": "W", "item_ids": [ids["co:1"]]}],
            "glance": [{"text": "A press piece.", "item_ids": [ids["press:1"]]}],
            "research": [], "changes": [], "x": [], "yc": [],
        }, "deepseek-flash", 1)
    t = client.get("/brief/2026-10-18").text
    body = t[t.index("<main>"):]  # the tab row keeps its day, as on every past day
    assert 'href="/digest/2026-10-18"' not in body and "News<span>no digest</span>" in body


def test_a_brief_without_a_top_story_still_has_its_day_and_byline(db, client):
    ids = _ids(db)
    with Store(db) as st:
        st.save_brief("2026-10-17", {
            "top": [], "glance": [{"text": "A press piece.", "item_ids": [ids["press:1"]]}],
            "research": [], "changes": [], "x": [], "yc": [],
        }, "deepseek-flash", 3)
    t = client.get("/").text
    assert "<h1>Saturday 17 October</h1>" in t and "Written by deepseek-flash at" in t
    assert "No top story; the brief has notes only" in client.get("/archive").text


def test_a_password_guards_every_page_when_set(db):
    s = Settings(_env_file=None, ntfy_url="http://ntfy.test", ntfy_topic="news",
                 ainews_reader_user="rob", ainews_reader_password="pw")
    c = TestClient(create_app(db_path=db, config=CFG, settings=s))
    for path in ("/", "/news", "/style.css", "/healthz", "/archive"):
        r = c.get(path)
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic"), path
        assert "Co ships" not in r.text
    assert c.get("/news", auth=("rob", "nope")).status_code == 401
    assert c.get("/news", auth=("bob", "pw")).status_code == 401
    assert c.get("/news", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert c.get("/news", auth=("rob", "pw")).status_code == 200
    assert c.get("/healthz", auth=("rob", "pw")).json()["events"] == 5


def test_no_password_is_asked_without_both_settings(db):
    s = Settings(_env_file=None, ainews_reader_user="rob")
    c = TestClient(create_app(db_path=db, config=CFG, settings=s))
    assert c.get("/news").status_code == 200


# -- the visual polish: numerals, marks, the illustration -------------------------------------

def test_top_stories_are_numbered_in_their_displayed_order(db, client):
    ids = _ids(db)
    top = [{"headline": f"Story {n}", "summary": "S.", "why": "W.", "item_ids": [ids["co:1"]]}
           for n in (1, 2, 3)]
    with Store(db) as st:
        st.save_brief("2026-10-17", {"top": top, "glance": [], "research": [], "changes": [],
                                     "x": [], "yc": []}, "deepseek-flash", 3)
    t = client.get("/").text
    assert t.index(">01<") < t.index("Story 1") < t.index(">02<") < t.index("Story 2")
    assert t.index(">03<") < t.index("Story 3") and ">04<" not in t
    assert t.count("<strong>Why it matters:</strong>") == 3  # every story keeps its analysis


def test_briefly_columns_carry_their_kind_and_the_illustration_is_drawn_here(db, client):
    ids = _ids(db)
    with Store(db) as st:
        st.save_brief("2026-10-17", {
            "top": [{"headline": "H", "summary": "S.", "why": "W.", "item_ids": [ids["co:1"]]}],
            "glance": [{"text": "G.", "item_ids": [ids["press:1"]]}], "research": [],
            "changes": [{"text": "C.", "item_ids": [ids["w:1"]]}], "x": [], "yc": [],
        }, "deepseek-flash", 3)
    t = client.get("/").text
    assert 'class="briefly__col briefly__col--glance"' in t
    assert 'class="briefly__col briefly__col--changes"' in t and "briefly__col--research" not in t
    illo = t[t.index('<figure class="illo">'):t.index("</figure>")]
    assert "<svg" in illo and "src=" not in illo and "http" not in illo.replace(
        "http://www.w3.org", "")
    css = client.get("/style.css").text
    assert "url(" in css and "url(\"http" not in css and "url(http" not in css  # local only


# -- analytics: off unless the deployment points AINEWS_ANALYTICS_DIR at its own script -----------


def test_analytics_are_off_by_default(db, client):
    for path in ("/", "/news", "/research", "/posts", "/yc", "/changes", "/archive"):
        t = client.get(path).text
        assert "/analytics/" not in t and "<script" not in t, path
        assert 'href="/privacy"' not in t, path
    assert client.get("/analytics/kit.js").status_code == 404
    assert client.get("/analytics/config.json").status_code == 404
    assert client.get("/privacy").status_code == 404


def test_analytics_folder_without_a_script_turns_nothing_on(db, tmp_path):
    folder = tmp_path / "analytics"
    folder.mkdir()
    (folder / "config.json").write_text("{}")
    s = Settings(_env_file=None, ainews_analytics_dir=folder)
    c = TestClient(create_app(db_path=db, config=CFG, settings=s))
    assert "/analytics/kit.js" not in c.get("/").text
    assert c.get("/analytics/config.json").status_code == 404


def test_analytics_folder_loads_its_script_once_on_every_page(db, tmp_path):
    folder = tmp_path / "analytics"
    folder.mkdir()
    (folder / "kit.js").write_text("/* kit */")
    (folder / "config.json").write_text('{"site": "x"}')
    (folder / "privacy.html").write_text("<h1>Analytics here</h1><p>What is sent.</p>")
    (folder / "secret.txt").write_text("not served")
    s = Settings(_env_file=None, ainews_analytics_dir=folder)
    c = TestClient(create_app(db_path=db, config=CFG, settings=s))
    for path in ("/", "/news", "/research", "/posts", "/yc", "/changes", "/archive", "/privacy"):
        t = c.get(path).text
        assert t.count('<script src="/analytics/kit.js" defer></script>') == 1, path
        assert 'href="/privacy"' in t, path
    js = c.get("/analytics/kit.js")
    assert js.status_code == 200 and js.text == "/* kit */"
    assert js.headers["content-type"].startswith("text/javascript")
    assert c.get("/analytics/config.json").json() == {"site": "x"}
    assert c.get("/analytics/secret.txt").status_code == 404
    assert c.get("/analytics/privacy.html").status_code == 404
    assert c.get("/analytics/..%2Fsecret.txt").status_code == 404
    assert c.get("/privacy.html").status_code == 404
    p = c.get("/privacy")
    assert p.status_code == 200 and "<h1>Analytics here</h1>" in p.text


def test_analytics_are_served_under_their_folders_name(db, tmp_path):
    folder = tmp_path / "site-stats"
    folder.mkdir()
    (folder / "kit.js").write_text("/* kit */")
    s = Settings(_env_file=None, ainews_analytics_dir=folder)
    c = TestClient(create_app(db_path=db, config=CFG, settings=s))
    assert c.get("/").text.count('<script src="/site-stats/kit.js" defer></script>') == 1
    assert c.get("/site-stats/kit.js").text == "/* kit */"
    assert c.get("/analytics/kit.js").status_code == 404
    bad = tmp_path / "Bad Name"
    bad.mkdir()
    (bad / "kit.js").write_text("/* kit */")
    c = TestClient(create_app(db_path=db, config=CFG,
                              settings=Settings(_env_file=None, ainews_analytics_dir=bad)))
    assert "<script" not in c.get("/").text


def test_the_reader_is_branded_ai_briefing(db, client):
    page = client.get("/news").text
    assert "<title>News · AI Briefing</title>" in page or "· AI Briefing</title>" in page
    assert '<a class="masthead__name" href="/">AI Briefing</a>' in page
    assert '<a class="colophon__name" href="/">AI Briefing</a>' in page
    assert "AI News" not in page

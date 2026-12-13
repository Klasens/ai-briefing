from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from ainews.cli import cmd_digest_build, cmd_digest_show
from ainews.config import MonitoringConfig
from ainews.digest import build_digest, excerpt, load_digest, render_text, window_end
from ainews.events import Event

DAY = date(2026, 10, 17)
CUT = datetime(2026, 10, 17, 7, 15, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)


@pytest.fixture
def cfg():
    return MonitoringConfig.model_validate(
        {
            "x": {"enabled": False, "thresholds": {"min_likes": 1}},
            "rss": {
                "feeds": [
                    {"id": "co", "name": "Co", "url": "https://co.example/f",
                     "category": "announcements", "priority": 1},
                    {"id": "lab", "name": "Lab", "url": "https://lab.example/f",
                     "category": "research", "priority": 3},
                    {"id": "hn", "name": "HN", "url": "https://hnrss.org/x",
                     "category": "community", "priority": 2},
                    {"id": "press", "name": "Press", "url": "https://press.example/f",
                     "category": "news", "priority": 2},
                ]
            },
            "digest": {"max_items": 40, "section_caps": {"news": 2}},
        }
    )


def save(store, sid, url, *, source="rss", kind="article", seen=CUT - timedelta(hours=1),
         occurred=None, feed="press", prio=2, cat="news", metrics=None, author=None, text=""):
    tags = [f"feed:{feed}", f"priority:{prio}"] if kind == "article" else []
    e = Event(source=source, kind=kind, source_id=sid, url=url, title=f"T {sid}", tags=tags,
              categories=[cat], occurred_at=occurred or seen, observed_at=seen,
              metrics=metrics or {}, author=author, text=text)
    store.save(e)
    return e


def leads(d, name):
    return [i.lead.id for s in d.sections if s.name == name for i in s.items]


def test_window_end_is_local_time_in_utc(cfg):
    assert window_end(cfg, DAY) == CUT
    # Winter: EST is UTC-5, so 07:15 local is 12:15 UTC.
    assert window_end(cfg, date(2026, 12, 1)).hour == 12


def test_grouping_picks_lowest_priority_then_earliest(store, cfg):
    hn = save(store, "hn:1", "https://co.example/a?utm_source=hn", feed="hn", cat="community",
              metrics={"points": 50}, occurred=CUT - timedelta(hours=9))
    co = save(store, "co:1", "https://co.example/a/", feed="co", prio=1, cat="announcements",
              occurred=CUT - timedelta(hours=2))
    d = build_digest(store, cfg, DAY)
    assert leads(d, "announcements") == [co.id]
    assert leads(d, "community") == []
    assert [a.id for a in d.sections[0].items[0].also] == [hn.id]


def test_sections_order_and_research_is_left_to_its_tab(store, cfg):
    save(store, "lab:1", "https://lab.example/1", feed="lab", prio=3, cat="research")
    save(store, "2611.0001", "https://huggingface.co/papers/2611.0001", source="papers",
         kind="paper", cat="paper")
    press = save(store, "press:1", "https://press.example/1")
    x = save(store, "x:1", "https://x.com/a/status/1", source="x", kind="viral_post",
             cat="announcements", metrics={"like_count": 10})
    w = save(store, "w:1", "https://co.example/pricing", source="web", kind="page_changed",
             cat="pricing")
    d = build_digest(store, cfg, DAY)
    assert [s.name for s in d.sections] == [
        "announcements", "changes", "news", "analysis", "community", "x"]
    assert leads(d, "news") == [press.id]
    assert leads(d, "changes") == [w.id]
    assert leads(d, "x") == [x.id]


def test_order_within_section_priority_engagement_then_newest(store, cfg):
    old = save(store, "x:1", "https://x.com/a/1", source="x", kind="viral_post",
               metrics={"like_count": 100, "retweet_count": 0}, occurred=CUT - timedelta(hours=8))
    new = save(store, "x:2", "https://x.com/a/2", source="x", kind="viral_post",
               metrics={"like_count": 100, "retweet_count": 0}, occurred=CUT - timedelta(hours=2))
    top = save(store, "x:3", "https://x.com/a/3", source="x", kind="viral_post",
               metrics={"like_count": 50, "retweet_count": 30})  # 50 + 2*30 = 110
    hn_lo = save(store, "hn:1", "https://h/1", feed="hn", cat="community", metrics={"points": 5})
    hn_hi = save(store, "hn:2", "https://h/2", feed="hn", cat="community", metrics={"points": 9})
    p1 = save(store, "hn:3", "https://h/3", feed="hn", prio=1, cat="community")
    d = build_digest(store, cfg, DAY)
    assert leads(d, "x") == [top.id, new.id, old.id]
    assert leads(d, "community") == [p1.id, hn_hi.id, hn_lo.id]


def test_caps_count_dropped(store, cfg):
    for n in range(4):
        save(store, f"press:{n}", f"https://press.example/{n}")
    d = build_digest(store, cfg, DAY)
    assert len(leads(d, "news")) == 2 and d.dropped == 2
    cfg.digest.max_items = 1
    save(store, "co:1", "https://co.example/1", feed="co", prio=1, cat="announcements")
    d = build_digest(store, cfg, DAY)
    assert len(leads(d, "announcements")) == 1 and leads(d, "news") == [] and d.dropped == 4


def test_window_follows_previous_digest_and_rebuild_replaces(store, cfg):
    save(store, "press:0", "https://press.example/0", seen=CUT - timedelta(hours=1))
    first = build_digest(store, cfg, DAY)
    assert first.window_start == CUT - timedelta(hours=24)
    # Seen after the 17th's cut: in the 18th's digest, and the 18th starts where the 17th ended.
    late = save(store, "press:1", "https://press.example/1", seen=CUT + timedelta(hours=1),
                occurred=CUT - timedelta(days=3))
    nxt = build_digest(store, cfg, date(2026, 10, 18))
    assert nxt.window_start == CUT and leads(nxt, "news") == [late.id]
    again = build_digest(store, cfg, DAY)
    assert leads(again, "news") == leads(first, "news")
    assert store.conn.execute("SELECT COUNT(*) FROM digests").fetchone()[0] == 2


def test_load_and_render_round_trip(store, cfg):
    save(store, "co:1", "https://co.example/a", feed="co", prio=1, cat="announcements")
    save(store, "hn:1", "https://co.example/a", feed="hn", cat="community", metrics={"points": 7})
    built = build_digest(store, cfg, DAY)
    loaded = load_digest(store)
    assert loaded.date == DAY and loaded.dropped == built.dropped
    assert [[i.lead.id] + [a.id for a in i.also] for s in loaded.sections for i in s.items] == [
        [i.lead.id] + [a.id for a in i.also] for s in built.sections for i in s.items]
    text = render_text(loaded, cfg)
    assert "== announcements ==" in text and "also: HN 7 points" in text
    assert load_digest(store, date(2020, 1, 1)) is None


def art(title, text, kind="article"):
    return Event(source="rss" if kind == "article" else "x", kind=kind, source_id=f"f:{title}",
                 url="https://a.example/x", title=title, text=text, occurred_at=CUT)


def test_excerpt_skips_empty_title_repeats_and_other_kinds():
    assert excerpt(art("Big news", "BIG NEWS: Big news.")) == ""
    assert excerpt(art("GPT-5", "GPT5 launches today.")) == ""
    assert excerpt(art("GPT5", "GPT-5 launches today.")) == ""
    assert excerpt(art("Empty", "  \n ")) == ""
    assert excerpt(art("Post", "some text", kind="viral_post")) == ""
    assert excerpt(art("Short", " Just\n this. ")) == "Just this."


def test_excerpt_cuts_at_sentence_or_space():
    sentences = "A first sentence that runs on for a while. " * 6
    cut = excerpt(art("S", sentences), limit=100)
    assert cut == ("A first sentence that runs on for a while. " * 2).strip() + "…"
    words = "Short one. " + "word " * 60
    cut = excerpt(art("W", words), limit=100)
    assert cut.endswith("word…") and len(cut) <= 101 and "  " not in cut


def test_render_text_puts_excerpt_under_article(store, cfg):
    save(store, "co:1", "https://co.example/a", feed="co", prio=1, cat="announcements",
         text="What the publisher said.")
    text = render_text(build_digest(store, cfg, DAY), cfg)
    assert "\n  What the publisher said." in text


def test_cli_build_and_show(tmp_path, cfg, capsys):
    s = SimpleNamespace(ainews_db_path=tmp_path / "a.db")
    assert cmd_digest_show(s, cfg, SimpleNamespace(date=DAY)) == 1
    assert cmd_digest_build(s, cfg, SimpleNamespace(date=DAY)) == 0
    assert cmd_digest_show(s, cfg, SimpleNamespace(date=None)) == 0
    out = capsys.readouterr().out
    assert "digest 2026-10-17: 0 items" in out and "nothing new" in out


def test_shipped_digest_config(shipped_config):
    dg = shipped_config.digest
    assert dg.enabled and dg.time.strftime("%H:%M") == "07:15" and dg.max_items == 60
    assert dg.section_caps.x == 20

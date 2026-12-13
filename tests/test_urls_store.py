import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest

from ainews import store as st
from ainews.events import Event, EventKind, Source
from ainews.urls import canonical_url

T0 = datetime(2026, 10, 17, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("https://www.Example.com/a/?utm_source=x&b=1#frag", "https://example.com/a?b=1"),
        ("http://example.com", "https://example.com/"),
        ("https://example.com/p?z=2&a=1&fbclid=q&ref=hn", "https://example.com/p?a=1&z=2"),
        ("https://example.com/", "https://example.com/"),
        ("HTTP://WWW.EXAMPLE.COM:80/X/", "https://example.com/X"),
        ("https://e.com/p?gclid=1&mc_cid=2&mc_eid=3&UTM_medium=4", "https://e.com/p"),
        ("https://e.com/p?b=2&a=1&b=1", "https://e.com/p?a=1&b=2&b=1"),
        ("https://e.com/p?q=a%20b", "https://e.com/p?q=a%20b"),
        ("  not a url ", "not a url"),
        ("ftp://www.Example.com/a/", "ftp://www.Example.com/a/"),
        ("/relative/path/", "/relative/path/"),
        ("https://example.com:80/a", "https://example.com:80/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("https://User:PW@WWW.Example.com/a", "https://User:PW@example.com/a"),
    ],
)
def test_canonical_url(raw, expected):
    assert canonical_url(raw) == expected


def article(source_id, url, hours=0, **kw) -> Event:
    return Event(
        source=Source.RSS,
        kind=EventKind.ARTICLE,
        source_id=source_id,
        url=url,
        title=source_id,
        occurred_at=T0 + timedelta(hours=hours),
        **kw,
    )


def test_event_derives_canonical_url_unless_given():
    assert article("f:1", "https://www.x.com/a/?utm_medium=y").canonical_url == "https://x.com/a"
    assert article("f:2", "https://x.com/a", canonical_url="keep").canonical_url == "keep"


def test_migration_backfills_canonical_url(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for statement in filter(str.strip, st.MIGRATIONS[0].split(";")):
        conn.execute(statement)
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO events (id, dedup_key, schema_version, source, kind, source_id, url, title,"
        " text, occurred_at, first_seen_at, last_seen_at, companies, categories, tags, metrics,"
        " raw) VALUES ('i1', 'web:w:1', 1, 'web', 'page_changed', 'w:1',"
        " 'HTTPS://WWW.anthropic.com/legal/aup/', 't', '', '2026-10-16T00:00:00+00:00',"
        " '2026-10-16T00:00:00+00:00', '2026-10-16T00:00:00+00:00', '[]', '[]', '[]', '{}', '{}')"
    )
    conn.commit()
    conn.close()
    with st.Store(path) as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == len(st.MIGRATIONS)
        row = s.conn.execute("SELECT canonical_url FROM events WHERE id = 'i1'").fetchone()
        assert row[0] == "https://anthropic.com/legal/aup"
    with st.Store(path) as s:  # reopening runs nothing again
        assert s.count() == 1


def test_save_roundtrips_canonical_url(store):
    e = article("f:1", "https://www.x.com/a/")
    store.save(e)
    assert store.get(e.id).canonical_url == "https://x.com/a"


def test_query_filters_and_orders(store):
    a = article("co:1", "https://co.example/1", 1, companies=["co"], tags=["feed:co"])
    b = article("hn:1", "https://hn.example/1", 3, categories=["community"], tags=["feed:hn"])
    c = Event(
        source=Source.WEB,
        kind=EventKind.PAGE_CHANGED,
        source_id="w:1",
        url="https://co.example/pricing",
        title="pricing",
        occurred_at=T0 + timedelta(hours=2),
        companies=["co"],
        categories=["pricing"],
    )
    for e in (a, b, c):
        store.save(e)
    ids = lambda evs: [e.id for e in evs]  # noqa: E731
    assert ids(store.query()) == [b.id, c.id, a.id]
    assert ids(store.query(source="rss")) == [b.id, a.id]
    assert ids(store.query(company="co")) == [c.id, a.id]
    assert ids(store.query(category="pricing")) == [c.id]
    assert ids(store.query(feed="hn")) == [b.id]
    assert ids(store.query(feed="h")) == []  # whole tags only
    assert ids(store.query(since=T0 + timedelta(hours=2))) == [b.id, c.id]
    assert ids(store.query(until=T0 + timedelta(hours=2))) == [a.id]
    assert ids(store.query(limit=1, offset=1)) == [c.id]
    # A bound in another zone means the same instant.
    est = (T0 + timedelta(hours=2)).astimezone(timezone(timedelta(hours=-4)))
    assert ids(store.query(since=est)) == [b.id, c.id]


def test_by_canonical_groups_events(store):
    a = article("co:1", "https://co.example/n/nine", 1)
    b = article("hn:1", "https://co.example/n/nine/?utm_source=hn", 2)
    c = article("press:1", "https://press.example/a", 3)
    for e in (b, a, c):
        store.save(e)
    found = store.by_canonical(["https://co.example/n/nine", "https://none.example/"])
    assert [e.id for e in found["https://co.example/n/nine"]] == [a.id, b.id]
    assert found["https://none.example/"] == []
    assert store.by_canonical([]) == {}


def test_read_keeps_a_stored_id_that_was_not_derived(store):
    e = article("f:1", "https://x.com/a")
    store.save(e)
    store.conn.execute("UPDATE events SET id = 'hand' WHERE id = ?", (e.id,))
    assert [x.id for x in store.query()] == ["hand"]


def test_offset_times_are_stored_in_utc_so_bounds_compare(store):
    ny = timezone(timedelta(hours=-4))
    e = article("co:tz", "https://co.example/tz")
    e.occurred_at = datetime(2026, 10, 17, 1, 0, tzinfo=ny)  # 05:00Z
    e.observed_at = datetime(2026, 10, 16, 8, 0, tzinfo=ny)  # 12:00Z
    store.save(e)
    assert [x.id for x in store.query(since=datetime(2026, 10, 17, 4, 30, tzinfo=UTC))] == [e.id]
    start = datetime(2026, 10, 16, 11, 15, tzinfo=UTC)
    assert [x.id for x in store.seen_between(start, start + timedelta(days=1))] == [e.id]

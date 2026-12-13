from datetime import UTC, datetime

import pytest

from ainews.events import Event, EventKind, Source, event_id


def make(source_id="123", **kw) -> Event:
    return Event(
        source=Source.X,
        kind=EventKind.VIRAL_POST,
        source_id=source_id,
        url=f"https://x.com/i/status/{source_id}",
        title="t",
        occurred_at=datetime(2026, 10, 1, tzinfo=UTC),
        **kw,
    )


def test_id_is_deterministic_and_source_scoped():
    assert make().id == make().id == event_id("x", "123")
    assert event_id("x", "123") != event_id("web", "123")


def test_mismatched_id_rejected():
    with pytest.raises(ValueError):
        make(id=event_id("x", "999"))


def test_save_dedups_and_refreshes_metrics(store):
    first = store.save(make(metrics={"like_count": 600}, text="original"))
    again = store.save(make(metrics={"like_count": 900}, text="edited"))
    assert first.new and not again.new
    assert store.count() == 1
    stored = store.get(first.event_id)
    assert stored.metrics == {"like_count": 900}
    assert stored.text == "original"  # first observation is the record


def test_roundtrip(store):
    e = make(companies=["anthropic"], tags=["agents"], raw={"k": [1, 2]})
    store.save(e)
    got = store.get(e.id)
    assert got.model_dump(exclude={"observed_at"}) == e.model_dump(exclude={"observed_at"})


def test_cursors_and_usage(store):
    assert store.get_cursor("a") is None
    store.set_cursor("a", "1")
    store.set_cursor("a", "2")
    assert store.get_cursor("a") == "2"
    assert store.record_x_usage(["1", "2", "3"]) == 3
    assert store.record_x_usage(["2", "3", "4"]) == 1  # same UTC day: 2 and 3 already billed
    assert store.x_posts_billed_this_month() == 4


def test_migrations_are_idempotent(tmp_path):
    from ainews.store import MIGRATIONS, Store

    path = tmp_path / "m.db"
    Store(path).close()
    s = Store(path)
    assert s.conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    s.close()

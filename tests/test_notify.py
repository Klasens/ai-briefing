import sqlite3
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from ainews.cli import cmd_digest_notify
from ainews.config import MonitoringConfig
from ainews.digest import build_digest, window_end
from ainews.events import Event
from ainews.notify import (
    LAST_SENT_CURSOR,
    body,
    notify_digest,
    notify_failure,
    notify_test,
    push_pending,
)
from ainews.settings import Settings
from ainews.store import Store

DAY = date(2026, 10, 17)
CUT = datetime(2026, 10, 17, 7, 15, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
CFG = MonitoringConfig.model_validate(
    {
        "x": {"enabled": False, "thresholds": {"min_likes": 1}},
        "web": {"enabled": False},
        "rss": {"feeds": [{"id": "co", "name": "Co", "url": "https://co.example/f",
                           "category": "announcements", "priority": 1}]},
    }
)


def settings(**kw):
    base = {"ntfy_url": "https://ntfy.example/", "ntfy_topic": "ainews-test",
            "ainews_public_url": "https://news.example/"}
    return Settings(**{**base, **kw}, _env_file=None)


def digest(store, n=4, day=DAY):
    for i in range(n):
        seen = CUT - timedelta(hours=i + 1)
        store.save(Event(source="rss", kind="article", source_id=f"co:{i}",
                         url=f"https://co.example/{i}", title=f"Headline {i}",
                         tags=["feed:co", "priority:1"], categories=["announcements"],
                         occurred_at=seen, observed_at=seen))
    return build_digest(store, CFG, day)


class Ntfy:
    def __init__(self, status=200):
        self.status, self.sent = status, []

    def __call__(self, req):
        self.sent.append(req)
        if isinstance(self.status, Exception):
            raise self.status
        return httpx.Response(self.status, json={"id": "x"})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture
def store():
    with Store(":memory:") as s:
        yield s


def test_push_has_the_title_link_and_first_three_leads(store):
    ntfy = Ntfy()
    assert notify_digest(digest(store), settings(), ntfy.client(), store) is True
    [r] = ntfy.sent
    assert r.method == "POST" and str(r.url) == "https://ntfy.example/ainews-test"
    assert r.headers["title"] == "AI news, Saturday 17 Oct"
    assert r.headers["click"] == "https://news.example/brief/2026-10-17"
    assert r.headers["tags"] == "newspaper" and r.headers["priority"] == "default"
    assert "authorization" not in r.headers
    lines = r.content.decode().splitlines()
    assert lines == ["4 items", "- Headline 0", "- Headline 1", "- Headline 2"]
    assert store.get_cursor(LAST_SENT_CURSOR) == "2026-10-17"


def test_token_is_sent_as_bearer(store):
    ntfy = Ntfy()
    notify_digest(digest(store), settings(ntfy_token="tk_abc"), ntfy.client(), store)
    assert ntfy.sent[0].headers["authorization"] == "Bearer tk_abc"


def test_once_per_date_even_after_a_rebuild_unless_forced(store):
    ntfy = Ntfy()
    assert notify_digest(digest(store), settings(), ntfy.client(), store)
    rebuilt = build_digest(store, CFG, DAY)
    assert notify_digest(rebuilt, settings(), ntfy.client(), store) is False
    assert len(ntfy.sent) == 1
    assert notify_digest(rebuilt, settings(), ntfy.client(), store, force=True) is True
    assert len(ntfy.sent) == 2


def test_an_older_date_by_hand_does_not_move_the_cursor_back(store):
    ntfy = Ntfy()
    notify_digest(digest(store), settings(), ntfy.client(), store)
    older = build_digest(store, CFG, DAY - timedelta(days=1))
    assert notify_digest(older, settings(), ntfy.client(), store) is False  # may have gone out
    assert notify_digest(older, settings(), ntfy.client(), store, force=True) is True
    assert len(ntfy.sent) == 2 and store.get_cursor(LAST_SENT_CURSOR) == "2026-10-17"


class BrokenCursor:
    def __init__(self, store, fail_on):
        self.store, self.fail_on = store, fail_on

    def get_cursor(self, name):
        if self.fail_on == "get":
            raise sqlite3.OperationalError("database is locked")
        return self.store.get_cursor(name)

    def set_cursor(self, name, value):
        raise sqlite3.OperationalError("database is locked")


def test_cursor_failures_never_raise(store):
    dg = digest(store)
    ntfy = Ntfy()
    assert notify_digest(dg, settings(), ntfy.client(), BrokenCursor(store, "get")) is False
    assert not ntfy.sent
    assert notify_digest(dg, settings(), ntfy.client(), BrokenCursor(store, "set")) is True
    assert len(ntfy.sent) == 1


def test_unconfigured_warns_once_and_sends_nothing(store, caplog):
    ntfy = Ntfy()
    assert notify_digest(digest(store), Settings(_env_file=None), ntfy.client(), store) is False
    assert not ntfy.sent and len(caplog.records) == 1 and caplog.records[0].levelname == "WARNING"


@pytest.mark.parametrize("status", [503, 401, httpx.ConnectError("down"), RuntimeError("odd")])
def test_failure_returns_false_and_leaves_the_cursor(store, status):
    ntfy = Ntfy(status)
    assert notify_digest(digest(store), settings(), ntfy.client(), store) is False
    assert store.get_cursor(LAST_SENT_CURSOR) is None
    assert notify_digest(digest(store), settings(), Ntfy().client(), store) is True


def test_empty_digest_still_pushes_and_without_a_public_url_has_no_link(store):
    ntfy = Ntfy()
    assert notify_digest(digest(store, n=0), settings(ainews_public_url=None), ntfy.client(), store)
    r = ntfy.sent[0]
    assert "click" not in r.headers and "Nothing new" in r.content.decode()


def test_cli_notify_without_a_stored_digest_fails(tmp_path, capsys):
    s = settings(ainews_db_path=tmp_path / "a.db")
    assert cmd_digest_notify(s, CFG, SimpleNamespace(date=None, force=False, test=False)) == 1
    assert "no digest stored" in capsys.readouterr().out


def test_body_lists_three_problems_then_a_count(store):
    d = digest(store, n=0)
    b = body(d, problems=["a", "b", "c", "d", "e"])
    assert b.splitlines() == ["Nothing new since the last digest.", "! a", "! b", "! c", "+2 more"]
    assert body(d, problems=["a"]).endswith("! a")
    assert "!" not in body(d)


def test_push_pending_retries_until_sent_then_stays_quiet(store):
    d = digest(store)
    slot = window_end(CFG, d.date)
    ntfy = Ntfy(status=503)
    with ntfy.client() as c:
        assert push_pending(store, CFG, settings(), c, slot + timedelta(minutes=15)) is False
        assert store.get_cursor(LAST_SENT_CURSOR) is None
        ntfy.status = 200
        assert push_pending(store, CFG, settings(), c, slot + timedelta(minutes=30)) is True
        assert push_pending(store, CFG, settings(), c, slot + timedelta(minutes=45)) is False
    assert len(ntfy.sent) == 2
    assert store.get_cursor(LAST_SENT_CURSOR) == DAY.isoformat()
    assert "not sent" not in ntfy.sent[1].content.decode()


def test_push_pending_only_inside_twelve_hours_after_the_slot(store):
    d = digest(store)
    slot = window_end(CFG, d.date)
    ntfy = Ntfy()
    with ntfy.client() as c:
        assert push_pending(store, CFG, settings(), c, slot - timedelta(minutes=1)) is False
        late = slot + timedelta(hours=12, seconds=1)
        assert push_pending(store, CFG, settings(), c, late) is False
    assert ntfy.sent == []


def test_push_pending_without_a_digest_or_with_a_broken_store_is_false(store):
    ntfy = Ntfy()
    with ntfy.client() as c:
        assert push_pending(store, CFG, settings(), c, CUT) is False
        broken = Store(":memory:")
        broken.close()
        assert push_pending(broken, CFG, settings(), c, CUT) is False
    assert ntfy.sent == []


def test_failure_push_names_the_date_and_leaves_the_cursor(store):
    store.set_cursor(LAST_SENT_CURSOR, "2026-10-16")
    ntfy = Ntfy()
    with ntfy.client() as c:
        assert notify_failure(DAY, "OperationalError: disk I/O error", settings(), c, store)
    req = ntfy.sent[0]
    assert req.headers["Title"] == "AI news: digest for 2026-10-17 failed"
    assert req.content.decode() == "OperationalError: disk I/O error"
    assert store.get_cursor(LAST_SENT_CURSOR) == "2026-10-16"
    with Ntfy(status=httpx.ConnectError("down")).client() as c:
        assert notify_failure(DAY, "x", settings(), c, store) is False


def test_test_push_and_its_cli_exit_codes(tmp_path):
    ntfy = Ntfy()
    with ntfy.client() as c:
        assert notify_test(settings(), c) is True
        assert notify_test(Settings(_env_file=None), c) is False
    assert ntfy.sent[0].content == b"ainews test push"
    args = SimpleNamespace(date=None, force=False, test=True)
    assert cmd_digest_notify(Settings(_env_file=None), CFG, args) == 1

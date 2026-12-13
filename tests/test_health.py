from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ainews import health
from ainews.cli import main
from ainews.config import MonitoringConfig
from ainews.health import check
from ainews.scheduler import Every, Job, run_pending
from ainews.settings import Settings
from ainews.sources.rss.collector import RssCollector

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parent.parent
T = datetime(2026, 10, 23, 10, 0, tzinfo=UTC)


def boom():
    raise RuntimeError("feed host down\nsecond line")


def test_jobs_record_success_and_failure(store):
    jobs = [
        Job("good", Every(timedelta(minutes=5)), lambda: "ok"),
        Job("bad", Every(timedelta(minutes=5)), boom),
    ]
    run_pending(jobs, now=lambda: T, store=store)
    assert store.get_cursor("job:good:ok_at") == T.isoformat()
    assert store.get_cursor("job:good:failed_at") is None
    assert store.get_cursor("job:bad:failed_at") == T.isoformat()
    assert store.get_cursor("job:bad:error") == "feed host down"
    assert store.get_cursor("job:bad:ok_at") is None


def test_job_error_is_capped_and_kept_after_recovery(store):
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("x" * 500)
        return "ok"

    jobs = [Job("flaky", Every(timedelta(minutes=5)), flaky)]
    run_pending(jobs, now=lambda: T, store=store)
    assert store.get_cursor("job:flaky:error") == "x" * 200
    later = T + timedelta(minutes=5)
    run_pending(jobs, now=lambda: later, store=store)
    assert store.get_cursor("job:flaky:ok_at") == later.isoformat()
    assert store.get_cursor("job:flaky:failed_at") == T.isoformat()
    assert store.get_cursor("job:flaky:error") == "x" * 200  # success does not delete it


def test_job_without_store_records_nothing(store):
    run_pending([Job("plain", Every(timedelta(minutes=5)), lambda: "ok")], now=lambda: T)
    assert store.get_cursor("job:plain:ok_at") is None


def test_delete_cursor(store):
    store.set_cursor("x", "1")
    store.delete_cursor("x")
    store.delete_cursor("never-set")
    assert store.get_cursor("x") is None


def test_feed_failing_twice_then_recovering(store):
    cfg = MonitoringConfig.model_validate(
        {
            "companies": [],
            "x": {"enabled": False, "thresholds": {"min_likes": 1}},
            "web": {"enabled": False},
            "rss": {
                "feeds": [
                    {
                        "id": "f",
                        "name": "f",
                        "url": "https://feed.example/rss",
                        "category": "news",
                        "priority": 2,
                    }
                ]
            },
        }
    )
    status = {"code": 503}
    body = (FIXTURES / "rss2.xml").read_text()

    def handler(req: httpx.Request) -> httpx.Response:
        if status["code"] == 200:
            return httpx.Response(200, text=body)
        return httpx.Response(status["code"], text="down")

    rss = RssCollector(store, cfg, client=httpx.Client(transport=httpx.MockTransport(handler)))

    first = rss.collect(T, force=True)
    assert "f" in first.errors
    assert store.get_cursor("rss:f:failed_at") == T.isoformat()
    assert store.get_cursor("rss:f:failing_since") == T.isoformat()
    assert "503" in store.get_cursor("rss:f:error")

    second_at = T + timedelta(hours=1)
    status["code"] = 502
    rss.collect(second_at, force=True)
    assert store.get_cursor("rss:f:failed_at") == second_at.isoformat()
    assert store.get_cursor("rss:f:failing_since") == T.isoformat()  # the first failure
    assert "502" in store.get_cursor("rss:f:error")

    status["code"] = 200
    third = rss.collect(T + timedelta(hours=2), force=True)
    assert not third.errors
    assert store.get_cursor("rss:f:error") is None
    assert store.get_cursor("rss:f:failing_since") is None
    assert store.get_cursor("rss:f:failed_at") == second_at.isoformat()  # kept


def test_not_modified_clears_feed_error(store):
    cfg = MonitoringConfig.model_validate(
        {
            "companies": [],
            "x": {"enabled": False, "thresholds": {"min_likes": 1}},
            "web": {"enabled": False},
            "rss": {
                "feeds": [
                    {"id": "f", "name": "f", "url": "https://feed.example/rss",
                     "category": "news", "priority": 2}
                ]
            },
        }
    )
    store.set_cursor("rss:f:error", "HTTPStatusError: old")
    store.set_cursor("rss:f:failing_since", T.isoformat())
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(304)))
    RssCollector(store, cfg, client=client).collect(T, force=True)
    assert store.get_cursor("rss:f:error") is None
    assert store.get_cursor("rss:f:failing_since") is None


# -- check: the record as plain sentences ---------------------------------------------------

NOON = datetime(2026, 10, 23, 16, 0, tzinfo=UTC)  # 12:00 in New York
EARLY = datetime(2026, 10, 23, 10, 0, tzinfo=UTC)  # 06:00, before the 07:15 digest


def off():
    return Settings(_env_file=None)


def pushing():
    return Settings(_env_file=None, ntfy_url="http://ntfy.test", ntfy_topic="news")


def save_digest(store, day):
    store.save_digest(day, NOON, NOON, NOON, {}, 0)


def test_nothing_configured_says_so(store, shipped_config):
    h = check(store, shipped_config, off(), NOON)
    text = " | ".join(h.problems)
    assert "no digest for 2026-10-23" in text
    assert "push not configured" in text
    assert "X is off: no X_BEARER_TOKEN" in h.notes
    assert "page watches are off: no CHANGEDETECTION_API_KEY" in h.notes
    assert not h.ok


def test_before_the_slot_no_digest_is_expected(store, shipped_config):
    assert check(store, shipped_config, pushing(), EARLY).ok


def test_job_failure_until_a_later_success(store, shipped_config):
    store.set_cursor("job:web.collect:failed_at", NOON.isoformat())
    store.set_cursor("job:web.collect:error", "ConnectError: refused")
    save_digest(store, "2026-10-23")
    store.set_cursor(health.LAST_SENT_CURSOR, "2026-10-23")
    h = check(store, shipped_config, pushing(), NOON)
    assert h.problems == ["web.collect failed at Fri 12:00: ConnectError: refused"]
    store.set_cursor("job:web.collect:ok_at", (NOON + timedelta(seconds=1)).isoformat())
    assert check(store, shipped_config, pushing(), NOON).ok


def test_job_failure_with_no_message(store, shipped_config):
    store.set_cursor("job:x.collect:failed_at", NOON.isoformat())
    store.set_cursor("job:x.collect:error", "")
    store.set_cursor("job:x.collect:ok_at", EARLY.isoformat())
    h = check(store, shipped_config, pushing(), EARLY + timedelta(hours=1))
    assert h.problems == ["x.collect failed at Fri 12:00 (no message)"]


def test_failing_feed_names_feed_time_and_error(store, shipped_config):
    f = shipped_config.rss.feeds[0]
    store.set_cursor(f"rss:{f.id}:failing_since", "2026-10-22T12:00:00+00:00")
    store.set_cursor(f"rss:{f.id}:error", "HTTPStatusError: 503")
    h = check(store, shipped_config, pushing(), EARLY)
    assert h.problems == [f"feed {f.name} failing since Thu 08:00: HTTPStatusError: 503"]


def test_old_times_carry_the_date(store, shipped_config):
    f = shipped_config.rss.feeds[0]
    store.set_cursor(f"rss:{f.id}:failing_since", "2026-10-01T12:00:00+00:00")
    assert "since 2026-10-01 08:00" in check(store, shipped_config, pushing(), EARLY).problems[0]


def test_push_not_sent_after_the_slot(store, shipped_config):
    save_digest(store, "2026-10-23")
    assert check(store, shipped_config, pushing(), NOON).problems == [
        "push for 2026-10-23 not sent"
    ]
    store.set_cursor(health.LAST_SENT_CURSOR, "2026-10-22")
    assert check(store, shipped_config, pushing(), NOON).problems == [
        "push for 2026-10-23 not sent"
    ]
    assert check(store, shipped_config, pushing(), EARLY).ok
    store.set_cursor(health.LAST_SENT_CURSOR, "2026-10-23")
    assert check(store, shipped_config, pushing(), NOON).ok


def test_status_command_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AINEWS_DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("AINEWS_CONFIG", str(ROOT / "config" / "monitoring.yaml"))
    for key in ("NTFY_URL", "NTFY_TOPIC"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    assert main(["status"]) == 1
    out = capsys.readouterr().out
    assert "problem: push not configured" in out
    assert "note: X is off" in out
    assert "no job has succeeded yet" in out


def test_check_command_says_x_is_off_without_a_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AINEWS_DB_PATH", str(tmp_path / "c.db"))
    monkeypatch.setenv("AINEWS_CONFIG", str(ROOT / "config" / "monitoring.yaml"))
    monkeypatch.setenv("X_BEARER_TOKEN", "")
    monkeypatch.chdir(tmp_path)  # no .env here
    assert main(["check"]) == 0
    assert "X: off (no X_BEARER_TOKEN)" in capsys.readouterr().out


def keyed():
    return Settings(_env_file=None, deepseek_api_key="k", ntfy_url="http://ntfy.test",
                    ntfy_topic="news")


def brief_problems(h):
    return [p for p in h.problems if "brief" in p]


def test_brief_off_without_a_key_is_a_note(store, shipped_config):
    h = check(store, shipped_config, pushing(), NOON)
    assert "brief is off: no DEEPSEEK_API_KEY" in h.notes and not brief_problems(h)


def test_no_brief_after_its_slot_and_a_failed_one(store, shipped_config):
    assert not brief_problems(check(store, shipped_config, keyed(), EARLY))
    late = datetime(2026, 10, 23, 11, 55, tzinfo=UTC)  # 07:55, 30 minutes after 07:25
    assert not brief_problems(check(store, shipped_config, keyed(), late - timedelta(seconds=1)))
    h = check(store, shipped_config, keyed(), late)
    assert brief_problems(h) == ["no brief for 2026-10-23 (due at 07:25)"]
    assert not any("brief is off" in n for n in h.notes)
    store.save_brief("2026-10-23", None, "m", 5, error="BriefRefused: declined")
    assert brief_problems(check(store, shipped_config, keyed(), EARLY)) == [
        "brief for 2026-10-23 failed: BriefRefused: declined"
    ]
    store.save_brief("2026-10-23", {"top": []}, "m", 5)
    assert not brief_problems(check(store, shipped_config, keyed(), NOON))


def test_paper_explanations_off_without_a_key_is_a_note(store, shipped_config):
    h = check(store, shipped_config, pushing(), NOON)
    assert "paper explanations are off: no DEEPSEEK_API_KEY" in h.notes
    keyed_ = Settings(_env_file=None, deepseek_api_key="k")
    notes = check(store, shipped_config, keyed_, NOON).notes
    assert not any("paper explanations" in n for n in notes)

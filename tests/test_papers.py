from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from ainews.config import MonitoringConfig
from ainews.sources.papers import collect_papers


def entry(pid: str, title: str, upvotes: int, listed: str, org: str | None = None) -> dict:
    return {
        "paper": {
            "id": pid, "title": title, "summary": f" {title} abstract. ", "upvotes": upvotes,
            "authors": [{"name": f"Author {i}"} for i in range(10)],
            "submittedOnDailyAt": listed, "publishedAt": "2026-10-30T00:00:00.000Z",
            "projectPage": "https://proj.example",
        },
        "organization": {"fullname": org} if org else None,
        "numComments": 3,
    }


DAYS = {
    "2026-11-06": [
        entry("2611.0001", "VFlash", 104, "2026-11-06T13:00:00.000Z", org="NVIDIA"),
        entry("2611.0002", "Harness-S", 65, "2026-11-06T14:00:00.000Z"),
    ],
}


def client(days: dict, status: dict | None = None) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.params["limit"] == "100"
        day = req.url.params["date"]
        if status and day in status:
            return httpx.Response(status[day])
        return httpx.Response(200, json=days.get(day, []))

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def cfg() -> MonitoringConfig:
    x = {"enabled": False, "thresholds": {"min_likes": 1}}
    return MonitoringConfig.model_validate({"x": x})


def test_defaults_and_shipped(cfg, shipped_config):
    assert not cfg.papers.enabled and cfg.papers.show == 15
    assert cfg.papers.interval == timedelta(hours=3)
    assert shipped_config.papers.enabled


def test_a_paper_is_stored_on_its_listing_day(store, cfg):
    assert collect_papers(store, cfg, client(DAYS), date(2026, 11, 6)) == (2, 2)
    e = {x.title: x for x in store.query(source="papers")}["VFlash"]
    assert e.url == "https://huggingface.co/papers/2611.0001" and e.source_id == "2611.0001"
    assert e.kind == "paper" and e.text == "VFlash abstract."
    assert e.author == "NVIDIA" and e.metrics == {"upvotes": 104, "comments": 3}
    # filed under the list's date, 06:00 New York, not its submittedOnDailyAt
    six_am = datetime(2026, 11, 6, 6, tzinfo=ZoneInfo("America/New_York"))
    assert e.occurred_at == e.observed_at == six_am
    assert e.categories == ["paper"] and e.tags == ["paper"]
    assert e.raw["arxiv_id"] == "2611.0001" and e.raw["project_page"] == "https://proj.example"
    assert len(e.raw["authors"]) == 8
    other = {x.title: x for x in store.query(source="papers")}["Harness-S"]
    assert other.author == ""
    day = store.seen_between(datetime(2026, 11, 6, tzinfo=UTC), datetime(2026, 11, 7, tzinfo=UTC))
    assert len(day) == 2


def test_seen_again_refreshes_metrics(store, cfg):
    days = {"2026-11-06": [entry("2611.0001", "VFlash", 104, "2026-11-06T13:00:00.000Z")]}
    collect_papers(store, cfg, client(days), date(2026, 11, 6))
    days["2026-11-06"][0]["paper"]["upvotes"] = 150
    assert collect_papers(store, cfg, client(days), date(2026, 11, 6)) == (0, 1)
    [e] = store.query(source="papers")
    assert e.metrics["upvotes"] == 150


def test_empty_or_missing_day_is_zero_and_errors_raise(store, cfg):
    assert collect_papers(store, cfg, client(DAYS), date(2026, 11, 7)) == (0, 0)
    missing = client(DAYS, {"2026-11-08": 404})
    assert collect_papers(store, cfg, missing, date(2026, 11, 8)) == (0, 0)
    with pytest.raises(httpx.HTTPStatusError):
        collect_papers(store, cfg, client(DAYS, {"2026-11-05": 500}), date(2026, 11, 5))


def test_backfill_command_collects_oldest_first_and_fails_only_on_error(
    tmp_path, cfg, monkeypatch, capsys
):
    from types import SimpleNamespace

    from ainews import cli

    days = {**DAYS, "2026-11-04": [entry("2611.0009", "Older", 9, "2026-11-04T13:00:00.000Z")]}
    monkeypatch.setattr(cli, "_http_client", lambda _cfg: client(days, {"2026-11-05": 500}))
    s = SimpleNamespace(ainews_db_path=tmp_path / "p.db")
    args = cli.build_parser().parse_args(
        ["papers", "collect", "--date", "2026-11-07", "--days", "4"]
    )
    assert args.fn(s, cfg, args) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "2026-11-04: 1 new, 1 listed"
    assert lines[1].startswith("2026-11-05: error: HTTPStatusError")
    assert lines[2:] == ["2026-11-06: 2 new, 2 listed", "2026-11-07: 0 new, 0 listed"]

    monkeypatch.setattr(cli, "_http_client", lambda _cfg: client(days))
    args = cli.build_parser().parse_args(["papers", "collect", "--date", "2026-11-06"])
    assert args.fn(s, cfg, args) == 0
    assert capsys.readouterr().out == "2026-11-06: 0 new, 2 listed\n"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["papers", "collect", "--days", "0"])


def test_a_paper_submitted_the_evening_before_is_filed_under_its_list(store, cfg):
    days = {"2026-11-06": [entry("2611.0009", "Late", 9, "2026-11-05T21:30:00.000Z")]}
    collect_papers(store, cfg, client(days), date(2026, 11, 6))
    [e] = store.query(source="papers")
    assert e.occurred_at.astimezone(ZoneInfo("America/New_York")).date() == date(2026, 11, 6)


def test_todays_list_is_seen_when_fetched(store, cfg):
    today = datetime.now(ZoneInfo("America/New_York")).date()
    days = {today.isoformat(): [entry("2611.0010", "Today", 1, "2026-11-05T21:30:00.000Z")]}
    before = datetime.now(UTC)
    collect_papers(store, cfg, client(days), today)
    [e] = store.query(source="papers")
    assert e.observed_at >= before - timedelta(seconds=1)


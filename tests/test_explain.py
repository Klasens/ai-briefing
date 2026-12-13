import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from ainews.events import Event
from ainews.explain import EXPLAIN_SYSTEM, MAX_CHARS, _tidy, deepseek_ask, explain_papers
from ainews.settings import Settings

WHEN = datetime(2026, 11, 9, 11, 0, tzinfo=UTC)


def paper(n: int) -> Event:
    return Event(
        source="papers", kind="paper", source_id=f"2611.000{n}",
        url=f"https://huggingface.co/papers/2611.000{n}", title=f"Paper {n}",
        text=f"Abstract {n}.", categories=["paper"], tags=["paper"],
        occurred_at=WHEN, observed_at=WHEN,
    )


@pytest.fixture
def papers(store):
    ps = [paper(n) for n in range(3)]
    for p in ps:
        store.save(p)
    return ps


def test_keeps_only_asked_ids_and_skips_explained(store, shipped_config, papers):
    seen = []

    def ask(system, user):
        assert system == EXPLAIN_SYSTEM
        seen.append(user)
        return {papers[0].id: "  Did   a thing. ", papers[1].id: " ", "made-up": "Invented."}

    assert explain_papers(store, shipped_config, ask, papers) == 1
    assert all(f"id: {p.id}" in seen[0] and "Abstract" in seen[0] for p in papers)
    assert store.paper_notes([p.id for p in papers] + ["made-up"]) == {papers[0].id: "Did a thing."}

    def ask2(system, user):
        assert papers[0].id not in user
        return {papers[1].id: "B.", papers[2].id: "C."}

    assert explain_papers(store, shipped_config, ask2, papers) == 2

    def never(system, user):
        raise AssertionError("nothing left to explain")

    assert explain_papers(store, shipped_config, never, papers) == 0
    assert explain_papers(store, shipped_config, never, []) == 0


def test_a_paper_cited_by_the_start_of_its_id_is_kept(store, shipped_config, papers):
    def ask(system, user):
        return {papers[0].id[:8]: "Short id.", papers[1].id: "Full id."}

    assert explain_papers(store, shipped_config, ask, papers) == 2
    assert store.paper_notes([p.id for p in papers]) == {
        papers[0].id: "Short id.", papers[1].id: "Full id."}


def test_a_failed_ask_saves_nothing(store, shipped_config, papers):
    def boom(system, user):
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        explain_papers(store, shipped_config, boom, papers)
    assert store.paper_notes([p.id for p in papers]) == {}


def test_long_text_is_cut_at_a_sentence_end():
    text = "One sentence here. " * 50
    cut = _tidy(text)
    assert len(cut) <= MAX_CHARS and cut.endswith(".")
    assert _tidy("word " * 200).endswith("…")
    assert len(_tidy("x" * (MAX_CHARS + 1))) == MAX_CHARS


def answer(papers_json) -> httpx.Response:
    content = json.dumps({"papers": papers_json})
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {}})


def test_deepseek_ask_posts_and_parses(shipped_config):
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return answer([{"id": "a", "plain": "Plain."}, {"id": "b"}])

    settings = Settings(_env_file=None, deepseek_api_key="sekret")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert deepseek_ask(settings, shipped_config, client=client)("sys", "user") == {"a": "Plain."}
    assert seen["url"] == shipped_config.papers.explain_api
    assert seen["auth"] == "Bearer sekret"
    body = seen["body"]
    assert body["model"] == "deepseek-flash" and body["max_tokens"] == 12000
    assert body["response_format"] == {"type": "json_object"}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, text="bad key sekret"),
        httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]}),
        httpx.Response(200, json={"choices": []}),
        answer("oops"),
        answer({"id": "a", "plain": "Text."}),
    ],
)
def test_deepseek_ask_raises_without_the_key(shipped_config, response):
    settings = Settings(_env_file=None, deepseek_api_key="sekret")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: response))
    with pytest.raises(Exception) as err:
        deepseek_ask(settings, shipped_config, client=client)("s", "u")
    assert "sekret" not in str(err.value)


def test_settings_enable_deepseek_only_with_a_key():
    assert not Settings(_env_file=None).deepseek_enabled
    assert Settings(_env_file=None, deepseek_api_key="k").deepseek_enabled


def ranked(n: int, upvotes: int, day: int = 9) -> Event:
    when = datetime(2026, 11, day, 11, 0, tzinfo=UTC)  # 06:00 New York, its listing
    return Event(
        source="papers", kind="paper", source_id=f"2611.{day:02d}{n:02d}",
        url=f"https://huggingface.co/papers/2611.{day:02d}{n:02d}", title=f"Paper {day}/{n}",
        text="Abstract.", categories=["paper"], tags=["paper"], metrics={"upvotes": upvotes},
        occurred_at=when, observed_at=when,
    )


def test_a_day_explains_only_its_shown_papers(store, shipped_config):
    from datetime import date

    from ainews.sources.papers import shown_papers

    shipped_config.papers.show = 2
    for p in [ranked(1, 5), ranked(2, 50), ranked(3, 20), ranked(4, 99, day=8)]:
        store.save(p)
    assert [p.title for p in shown_papers(store, shipped_config, date(2026, 11, 9))] == [
        "Paper 9/2", "Paper 9/3"
    ]


def test_the_job_explains_and_a_failure_shows_but_does_not_raise(store, shipped_config):
    from datetime import date

    from ainews.cli import explain_day
    from ainews.health import job_failures

    tz = ZoneInfo("America/New_York")
    store.save(ranked(1, 5))
    day = date(2026, 11, 9)

    def down(system, user):
        raise RuntimeError("DeepSeek returned 503: busy")

    assert explain_day(store, shipped_config, down, day) == "0 explained, explaining failed"
    [failure] = job_failures(store, tz, datetime.now(UTC))
    assert failure.startswith("papers.explain failed") and "503" in failure
    ok = explain_day(store, shipped_config, lambda s, u: {ranked(1, 5).id: "Plain."}, day)
    assert ok == "1 explained" and not job_failures(store, tz, datetime.now(UTC))


def test_the_job_retries_yesterdays_papers_after_midnight(store, shipped_config):
    from datetime import date

    from ainews.cli import explain_day

    store.save(ranked(1, 5, day=8))
    asked = []

    def ask(system, user):
        asked.append(user)
        return {ranked(1, 5, day=8).id: "Plain."}

    assert explain_day(store, shipped_config, ask, date(2026, 11, 9)) == "1 explained"
    assert "Paper 8/1" in asked[0]


def test_the_job_retries_a_failure_from_days_ago_one_request_per_unexplained_day(
    store, shipped_config
):
    from datetime import date

    from ainews.cli import explain_day

    store.save(ranked(1, 5, day=3))  # six days before the 9th, still unexplained
    store.save(ranked(2, 5, day=7))
    store.save_paper_notes({ranked(2, 5, day=7).id: "Already."}, "deepseek-flash")
    asked = []

    def ask(system, user):
        asked.append(user)
        return {ranked(1, 5, day=3).id: "Plain."}

    assert explain_day(store, shipped_config, ask, date(2026, 11, 9)) == "1 explained"
    assert len(asked) == 1 and "Paper 3/1" in asked[0]  # explained days cost nothing


def test_the_command_explains_days_oldest_first_and_dry_run_calls_nothing(
    tmp_path, shipped_config, monkeypatch, capsys
):
    from ainews import cli
    from ainews.store import Store

    db = tmp_path / "c.db"
    with Store(db) as s:
        for p in [ranked(1, 5, day=8), ranked(2, 9, day=8), ranked(1, 5)]:
            s.save(p)
        s.save_paper_notes({ranked(2, 9, day=8).id: "Known."}, "m")
    settings = Settings(_env_file=None, ainews_db_path=db, deepseek_api_key="k")
    argv = ["papers", "explain", "--date", "2026-11-09", "--days", "2"]

    def never(*_a):
        raise AssertionError("dry run must not ask")

    monkeypatch.setattr(cli, "deepseek_ask", never)
    args = cli.build_parser().parse_args([*argv, "--dry-run"])
    assert args.fn(Settings(_env_file=None, ainews_db_path=db), shipped_config, args) == 0
    assert capsys.readouterr().out.splitlines() == [
        "2026-11-08: 1 need an explanation, 1 already",
        "2026-11-09: 1 need an explanation, 0 already",
    ]

    asked = []

    def fake_ask(system, user):
        asked.append(user)
        return {p.id: "Plain." for p in [ranked(1, 5, day=8), ranked(1, 5)] if p.id in user}

    monkeypatch.setattr(cli, "deepseek_ask", lambda _s, _c: fake_ask)
    args = cli.build_parser().parse_args(argv)
    assert args.fn(settings, shipped_config, args) == 0
    assert capsys.readouterr().out.splitlines() == [
        "2026-11-08: 1 explained, 1 already",
        "2026-11-09: 1 explained, 0 already",
    ]
    assert len(asked) == 2 and "Paper 8/1" in asked[0] and "Paper 8/2" not in asked[0]
    with pytest.raises(SystemExit):
        args.fn(Settings(_env_file=None, ainews_db_path=db), shipped_config, args)


def test_papers_are_asked_in_batches_and_a_failed_batch_does_not_lose_the_others(
    store, shipped_config
):
    from ainews.explain import BATCH, explain_papers

    papers = [ranked(n, 5) for n in range(1, 2 * BATCH + 2)]
    for p in papers:
        store.save(p)
    calls = []

    def ask(system, user):
        calls.append(user)
        if len(calls) == 2:
            raise ValueError("cut off")
        return {p.id: "Plain." for p in papers if p.id in user}

    with pytest.raises(ValueError):
        explain_papers(store, shipped_config, ask, papers)
    assert len(calls) == 3  # 2 * BATCH + 1 papers, BATCH to a request
    assert len(store.paper_notes([p.id for p in papers])) == BATCH + 1


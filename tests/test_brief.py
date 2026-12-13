import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from ainews.brief import (
    BriefOut,
    Line,
    TopStory,
    brief_candidates,
    build_brief,
    deepseek_ask,
    render_text,
    system_prompt,
    user_message,
)
from ainews.cli import main
from ainews.config import BriefConfig
from ainews.deepseek import match_id
from ainews.events import Event
from ainews.settings import Settings
from ainews.store import Store

ROOT = Path(__file__).resolve().parent.parent


def brief(headline: str = "H") -> dict:
    return BriefOut(
        top=[TopStory(headline=headline, summary="S", why="W", item_ids=["a"])],
        glance=[Line(text="g", item_ids=["b"])],
        changes=[],
        x=[],
        yc=[],
    ).model_dump()


def test_every_field_is_required():
    with pytest.raises(ValidationError):
        BriefOut(top=[], glance=[], changes=[], x=[])
    with pytest.raises(ValidationError):
        Line(text="no sources")


def test_shipped_config_turns_the_brief_on(shipped_config):
    b = shipped_config.brief
    assert b.enabled and b.model == "deepseek-flash" and b.effort == "high"
    assert b.time == time(7, 25) and b.max_items == 250 and "agents" in b.interests


def test_brief_config_defaults_and_checks():
    assert not BriefConfig().enabled
    for bad in ({"time": 725}, {"time": "07:25:30"}, {"timezone": "Mars/Base"},
                {"effort": "xhigh"}):
        with pytest.raises(ValidationError):
            BriefConfig.model_validate(bad)


def test_deepseek_ask_needs_a_key(shipped_config):
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        deepseek_ask(Settings(_env_file=None, deepseek_api_key=""), shipped_config)


def test_store_keeps_one_brief_a_day_and_failures(store):
    assert store.get_brief() is None and store.list_briefs() == []
    store.save_brief("2026-10-24", brief(), "deepseek-flash", 120)
    store.save_brief("2026-10-25", None, "deepseek-flash", 130, error="APIConnectionError: down")

    assert store.get_brief()["date"] == "2026-10-24"  # newest with a payload
    failed = store.get_brief("2026-10-25")
    assert failed["payload"] is None and failed["error"] == "APIConnectionError: down"
    assert failed["input_count"] == 130 and failed["model"] == "deepseek-flash"
    assert store.get_brief("2026-10-24")["payload"] == brief()
    assert store.get_brief("2026-10-23") is None

    store.save_brief("2026-10-25", brief("again"), "deepseek-flash", 131)  # a rerun replaces
    latest = store.get_brief()
    assert latest["date"] == "2026-10-25" and latest["error"] is None
    assert latest["payload"]["top"][0]["headline"] == "again" and latest["input_count"] == 131
    assert [r["date"] for r in store.list_briefs()] == ["2026-10-25", "2026-10-24"]


DAY = date(2026, 10, 25)
SEEN = datetime(2026, 10, 25, 5, 0, tzinfo=ZoneInfo("America/New_York"))


def article(sid: str, title: str, feed: str, cats: list[str], seen=SEEN, **kw) -> Event:
    return Event(source="rss", kind="article", source_id=sid, url=f"https://x.example/{sid}",
                 title=title, tags=[f"feed:{feed}"], categories=cats, occurred_at=seen,
                 observed_at=seen, **kw)


def test_candidates_link_launches_to_companies(store, shipped_config):
    store.upsert_yc_companies([{"slug": "acme", "name": "Acme", "batch": "Fall 2026",
                                "website": "", "one_liner": "Rockets for all"}])
    store.save(article("hn1", "Launch HN: Acme (YC F26) &amp; friends", "yc-launches", ["yc"]))
    store.save(article("hn2", "Launch HN: Gone (YC W12) - old", "yc-launches", ["yc"]))
    store.save(article("n1", "News", "techcrunch", ["news"]))
    c = {x["title"]: x for x in brief_candidates(store, shipped_config, DAY)}
    assert set(c) == {"Launch HN: Acme (YC F26) & friends", "News"}
    acme = c["Launch HN: Acme (YC F26) & friends"]
    assert acme["kind"] == "yc" and acme["source"] == "Launch HN"
    assert acme["company"] == "Acme · Fall 2026 · Rockets for all"
    assert c["News"]["company"] == "" and c["News"]["source"] == "TechCrunch AI"


def test_candidates_start_where_the_last_digest_ended(store, shipped_config):
    cut = SEEN - timedelta(hours=1)
    store.save_digest("2026-10-24", cut, cut - timedelta(days=1), cut, {}, 0)
    early = cut - timedelta(minutes=1)
    store.save(article("a", "Before the last digest", "techcrunch", ["news"], seen=early))
    store.save(article("b", "After it", "techcrunch", ["news"]))
    assert [x["title"] for x in brief_candidates(store, shipped_config, DAY)] == ["After it"]


def test_change_summary_is_its_first_six_lines(store, shipped_config):
    text = "\n".join(f"(changed) line {n}" for n in range(10))
    store.save(Event(source="web", kind="page_changed", source_id="w", url="https://co.example/p",
                     title="Changed: Co", text=text, occurred_at=SEEN, observed_at=SEEN))
    [c] = brief_candidates(store, shipped_config, DAY)
    assert c["kind"] == "change" and c["source"] == "page watch"
    assert c["summary"].splitlines() == [f"(changed) line {n}" for n in range(6)]


def test_yc_cap_keeps_launches_then_the_newest(store, shipped_config):
    oldest = SEEN - timedelta(hours=5)
    store.save(article("hn", "Launch HN: Acme (YC F26) - x", "yc-launches", ["yc"], seen=oldest))
    for n in range(45):
        ago = SEEN - timedelta(minutes=n)
        store.save(article(f"p{n:02}", f"Post {n}", f"yc-co{n}", ["yc"], seen=ago))
    titles = {x["title"] for x in brief_candidates(store, shipped_config, DAY)}
    assert titles == {"Launch HN: Acme (YC F26) - x"} | {f"Post {n}" for n in range(39)}


def test_system_prompt_carries_the_interests_and_the_rules(shipped_config):
    p = " ".join(system_prompt(shipped_config).split())  # unwrapped
    assert "frontier models, agents, engineering" in p and "three minutes" in p
    rules = ("item_ids", "one story", 'kind "change" only', "never under changes", "empty section")
    for rule in rules:
        assert rule in p, rule
    assert len(p.split()) < 600
    quiet = shipped_config.model_copy(deep=True)
    quiet.brief.interests = ""
    assert "{interests}" not in system_prompt(quiet)
    assert "cares most about" in system_prompt(quiet)
    quiet.brief.reader = ""
    assert "for one reader, who follows" in system_prompt(quiet)
    quiet.brief.reader = "Ada"
    assert "for one reader, Ada, who follows" in system_prompt(quiet)
    assert "{reader}" not in system_prompt(quiet)


def _brief(top_ids, glance_ids):
    return BriefOut(
        top=[TopStory(headline="Real", summary="s", why="w", item_ids=top_ids),
             TopStory(headline="  ", summary="s", why="w", item_ids=top_ids),
             TopStory(headline="Invented", summary="s", why="w", item_ids=["nope"])],
        glance=[Line(text="g", item_ids=glance_ids), Line(text="ghost", item_ids=[])],
        changes=[Line(text="c", item_ids=["nope"])],
        x=[],
        yc=[Line(text="y", item_ids=glance_ids)],
    )


def test_build_brief_sends_json_lines_and_keeps_only_real_ids(store, shipped_config):
    store.save(article("a", "Alpha <b>&amp;</b> co", "techcrunch", ["news"]))
    store.save(article("b", "Beta", "the-decoder", ["news"]))
    cands = brief_candidates(store, shipped_config, DAY)
    ids = [c["id"] for c in cands]
    seen = []

    def ask(system, user):
        seen.append((system, user))
        return _brief([ids[0], "made-up", ids[0], ids[1]], [ids[1]])

    out = build_brief(store, shipped_config, DAY, ask, "m")
    system, user = seen[0]
    assert system == system_prompt(shipped_config)
    assert user == user_message(cands) and user.count("\n") == 1
    assert all(json.loads(line)["id"] in ids for line in user.splitlines())
    assert json.loads(user.splitlines()[0]).keys() == cands[0].keys()
    assert out["top"] == [{"headline": "Real", "summary": "s", "why": "w", "item_ids": ids}]
    assert out["glance"] == [{"text": "g", "item_ids": [ids[1]]}] and out["changes"] == []
    assert out["yc"] == [{"text": "y", "item_ids": [ids[1]]}]
    row = store.get_brief(DAY.isoformat())
    assert row["payload"] == out and row["model"] == "m" and row["input_count"] == 2
    assert row["error"] is None


def test_build_brief_keeps_the_failure_and_reraises(store, shipped_config):
    store.save(article("a", "Alpha", "techcrunch", ["news"]))

    def boom(system, user):
        raise RuntimeError("DeepSeek returned 503\nsecond line")

    with pytest.raises(RuntimeError):
        build_brief(store, shipped_config, DAY, boom, "m")
    row = store.get_brief(DAY.isoformat())
    assert row["payload"] is None and row["error"] == "RuntimeError: DeepSeek returned 503"
    assert row["input_count"] == 1 and store.get_brief() is None

    def empty_message(system, user):
        raise ValueError()

    with pytest.raises(ValueError):
        build_brief(store, shipped_config, DAY, empty_message, "m")
    assert store.get_brief(DAY.isoformat())["error"] == "ValueError: "


def test_build_brief_takes_the_unique_start_of_an_id_for_the_id(store, shipped_config, caplog):
    # 2026-12-03: the model cited every item by its id's first eight characters.
    store.save(article("a", "Alpha", "techcrunch", ["news"]))
    store.save(article("b", "Beta", "the-decoder", ["news"]))
    ids = [c["id"] for c in brief_candidates(store, shipped_config, DAY)]

    out = build_brief(store, shipped_config, DAY,
                      lambda s, u: _brief([ids[0][:8], ids[1]], [ids[1][:8]]), "m")
    assert out["top"][0]["item_ids"] == ids and out["glance"][0]["item_ids"] == [ids[1]]
    assert store.get_brief(DAY.isoformat())["error"] is None
    # the made-up ids _brief carries are dropped and said in the log
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("name no candidate (e.g. nope" in m and "entries kept" in m for m in warned)


def test_match_id_takes_only_a_long_unique_start():
    given = {"a0a9a092-67ea-52e8", "a0a9a092-ffff-0000", "13b6f218-d6eb-58f5"}
    assert match_id("13b6f218-d6eb-58f5", given) == "13b6f218-d6eb-58f5"
    assert match_id("13b6f218", given) == "13b6f218-d6eb-58f5"
    assert match_id("a0a9a092", given) is None  # starts two ids
    assert match_id("13b6f21", given) is None  # too short to be taken for one
    assert match_id("deadbeef", given) is None


def test_a_brief_whose_every_entry_cites_unknown_items_is_a_failure(store, shipped_config):
    store.save(article("a", "Alpha", "techcrunch", ["news"]))

    with pytest.raises(ValueError, match="every entry cited items it was not given"):
        build_brief(store, shipped_config, DAY, lambda s, u: _brief(["x1"], ["x2"]), "m")
    row = store.get_brief(DAY.isoformat())
    assert row["payload"] is None and row["error"].startswith("ValueError: every entry cited")
    assert row["input_count"] == 1


def test_build_brief_with_nothing_collected_asks_nothing(store, shipped_config):
    def never(system, user):
        raise AssertionError("ask must not be called")

    out = build_brief(store, shipped_config, DAY, never, "m")
    assert out == {"top": [], "glance": [], "changes": [], "x": [], "yc": [], "research": []}
    assert store.get_brief(DAY.isoformat())["input_count"] == 0


def deepseek_reply(content: str, finish: str = "stop") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"finish_reason": finish,
                                                  "message": {"content": content}}]})


def ask_with(shipped_config, monkeypatch, handler):
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    return deepseek_ask(Settings(_env_file=None, deepseek_api_key="sekret"), shipped_config)


def test_deepseek_ask_posts_the_brief_and_validates_the_answer(shipped_config, monkeypatch):
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return deepseek_reply(json.dumps(brief()))

    out = ask_with(shipped_config, monkeypatch, handler)("sys", "user")
    assert out == BriefOut.model_validate(brief()) and seen["auth"] == "Bearer sekret"
    body = seen["body"]
    assert body["model"] == "deepseek-flash" and body["reasoning_effort"] == "high"
    assert body["response_format"] == {"type": "json_object"}
    assert [m["content"] for m in body["messages"]] == ["sys", "user"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, text="bad key sekret"),
        deepseek_reply('{"top": []}'),  # sections missing
        deepseek_reply(json.dumps(brief()), finish="length"),
        deepseek_reply(json.dumps(brief()), finish="content_filter"),
        deepseek_reply("not json"),
    ],
)
def test_deepseek_ask_raises_on_a_bad_answer(shipped_config, monkeypatch, response):
    with pytest.raises((RuntimeError, ValueError)) as err:
        ask_with(shipped_config, monkeypatch, lambda r: response)("s", "u")
    assert "sekret" not in str(err.value)


def test_render_text_lists_entries_with_their_links(store, shipped_config):
    e = article("n1", "News", "techcrunch", ["news"])
    store.save(e)
    store.save_brief("2026-10-25", brief(), "deepseek-flash", 2)
    text = render_text(store.get_brief("2026-10-25"), store.get_many([e.id]))
    assert text.splitlines()[0] == "ainews brief 2026-10-25: deepseek-flash, 2 candidates"
    assert "== Top ==\n- H\n  S\n  Why: W\n  a" in text  # an id not found is shown as the id
    assert "== At a glance ==\n- g\n  b" in text and "== On X ==" not in text
    store.save_brief("2026-10-25", BriefOut(top=[], glance=[Line(text="g", item_ids=[e.id])],
                     changes=[], x=[], yc=[]).model_dump(), "m", 1)
    assert f"- g\n  {e.url}" in render_text(store.get_brief("2026-10-25"), store.get_many([e.id]))
    store.save_brief("2026-10-25", None, "m", 3, error="BriefRefused: no")
    assert render_text(store.get_brief("2026-10-25"), {}).endswith("failed: BriefRefused: no")


def paper(n: int, upvotes: int, org: str = "", seen=SEEN) -> Event:
    return Event(source="papers", kind="paper", source_id=f"2610.{n:05d}",
                 url=f"https://huggingface.co/papers/2610.{n:05d}", title=f"Paper {n}",
                 text="Finds   things. " * 40, author=org, categories=["paper"], tags=["paper"],
                 metrics={"upvotes": upvotes}, occurred_at=seen, observed_at=seen)


def test_candidates_add_the_most_upvoted_papers(store, shipped_config):
    for n in range(20):
        store.save(paper(n, n, "NVIDIA" if n == 19 else ""))
    store.save(article("lab1", "A lab's research post", "lab", ["research"]))
    store.save(article("n1", "News", "techcrunch", ["news"]))
    cands = brief_candidates(store, shipped_config, DAY)
    papers = [c for c in cands if c["kind"] == "paper"]
    assert [c["engagement"] for c in papers] == list(range(19, 4, -1))
    assert papers[0]["source"] == "NVIDIA" and papers[1]["source"] == "Hugging Face Daily Papers"
    assert len(papers[0]["summary"]) == 400 and "  " not in papers[0]["summary"]
    assert {c["title"]: c["kind"] for c in cands if c["kind"] != "paper"} == {
        "A lab's research post": "article", "News": "article"}
    assert cands[-15:] == papers  # papers come last
    small = shipped_config.model_copy(deep=True)
    small.brief.max_items = 16
    cands = brief_candidates(store, small, DAY)
    assert len(cands) == 16 and sum(c["kind"] == "paper" for c in cands) == 15


def test_research_is_optional_kept_honest_and_rendered(store, shipped_config):
    assert BriefOut.model_validate(brief()).research == []  # a brief stored before research
    assert "research" in system_prompt(shipped_config) and 'kind "paper"' in system_prompt(
        shipped_config)
    p = paper(1, 9, "Lab One")
    store.save(p)
    pid = brief_candidates(store, shipped_config, DAY)[0]["id"]

    def ask(system, user):
        return BriefOut(top=[], glance=[Line(text="g", item_ids=[pid])], changes=[], x=[], yc=[],
                        research=[Line(text="It finds things.", item_ids=["nope", pid]),
                                  Line(text="ghost", item_ids=["nope"])])

    out = build_brief(store, shipped_config, DAY, ask, "m")
    assert out["research"] == [{"text": "It finds things.", "item_ids": [pid]}]
    text = render_text(store.get_brief(DAY.isoformat()), store.get_many([pid]))
    assert f"== Research ==\n- It finds things.\n  {p.url}" in text
    assert text.index("== At a glance ==") < text.index("== Research ==")


def test_brief_build_dry_run_counts_and_calls_nothing(tmp_path, monkeypatch, capsys):
    db = tmp_path / "b.db"
    with Store(db) as s:
        s.save(article("n1", "News", "techcrunch", ["news"]))
        s.save(article("n2", "More", "techcrunch", ["news"]))
    monkeypatch.setenv("AINEWS_DB_PATH", str(db))
    monkeypatch.setenv("AINEWS_CONFIG", str(ROOT / "config" / "monitoring.yaml"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    monkeypatch.chdir(tmp_path)  # no .env here
    assert main(["brief", "build", "--dry-run", "--date", DAY.isoformat()]) == 0
    out = capsys.readouterr().out
    assert f"brief {DAY.isoformat()}: 2 candidates (2 article)" in out
    assert "characters; nothing sent" in out
    with Store(db) as s:
        assert s.get_brief(DAY.isoformat()) is None
    with pytest.raises(SystemExit, match="DEEPSEEK_API_KEY"):
        main(["brief", "build", "--date", DAY.isoformat()])


def test_brief_show(tmp_path, monkeypatch, capsys):
    db = tmp_path / "s.db"
    monkeypatch.setenv("AINEWS_DB_PATH", str(db))
    monkeypatch.setenv("AINEWS_CONFIG", str(ROOT / "config" / "monitoring.yaml"))
    monkeypatch.chdir(tmp_path)
    assert main(["brief", "show"]) == 1
    assert "no brief stored" in capsys.readouterr().out
    with Store(db) as s:
        s.save_brief("2026-10-25", brief(), "deepseek-flash", 2)
    assert main(["brief", "show"]) == 0
    assert "- H" in capsys.readouterr().out

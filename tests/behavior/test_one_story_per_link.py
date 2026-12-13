"""Behaviour: one story is one digest item, and different stories stay apart.

The digest groups events by canonical link (`digest.build_digest`), so how `canonical_url`
normalises a link decides what counts as the same story. These tests run the demo day
(`tests/fixtures/demo-day.json`) through the store, the digest and the reader.
"""

import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ainews.config import load_config
from ainews.digest import load_digest
from ainews.reader.app import create_app
from ainews.settings import Settings
from ainews.store import Store

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "demo-day.json"
CONFIG = load_config(ROOT / "config" / "monitoring.yaml")

_spec = importlib.util.spec_from_file_location("demo_seed", ROOT / "scripts" / "demo" / "seed.py")
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)

ASK_HN = (
    "Ask HN: How do you review AI-written pull requests?",
    "Ask HN: What is your on-call setup as a solo founder?",
)
LAB = "Lab ships a smaller open model"


@pytest.fixture
def demo(tmp_path):
    path = tmp_path / "demo.db"
    with Store(path) as store:
        day = seed.load_day(store, CONFIG, FIXTURE)
        digest = load_digest(store, day)
    return path, day, digest


def items(digest, section):
    return next(s.items for s in digest.sections if s.name == section)


def test_ask_hn_threads_stay_separate(demo):
    path, day, digest = demo
    threads = [i for i in items(digest, "community") if i.lead.title in ASK_HN]
    merged = [a.title for i in threads for a in i.also if a.title in ASK_HN]
    assert len(threads) == 2 and not merged, (
        "two different Ask HN discussions were merged into one digest item: "
        f"expected 2 community items for {list(ASK_HN)}, got {len(threads)} "
        f"(listed under 'also': {merged})"
    )
    page = TestClient(
        create_app(db_path=path, config=CONFIG, settings=Settings(_env_file=None))
    ).get(f"/digest/{day.isoformat()}")
    assert page.status_code == 200
    for title in ASK_HN:
        assert title in page.text, f"the digest page lost the discussion {title!r}"


def test_one_story_from_two_feeds_is_one_item(demo):
    _, _, digest = demo
    lab = [i for s in digest.sections for i in s.items if i.lead.title == LAB]
    assert len(lab) == 1, (
        f"one story reached through two feeds should be one digest item, got {len(lab)}"
    )
    assert lab[0].lead.source_id == "huggingface:small-model", (
        "the story should be led by the lab's own post"
    )
    assert [a.source_id for a in lab[0].also] == ["hn-ai:42000003"], (
        "the Hacker News link to the same story should be listed under it"
    )

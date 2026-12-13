"""Plain-English explanations of papers: one or two sentences each, written by DeepSeek from the
paper's title and abstract alone, and stored by paper id.
"""

from __future__ import annotations

import re
from collections.abc import Callable

import httpx

from ainews.config import MonitoringConfig
from ainews.deepseek import chat_json, match_id
from ainews.events import Event
from ainews.settings import Settings
from ainews.store import Store

# `ask(system, user)` returns {paper id: plain text}. It raises when the call fails.
Ask = Callable[[str, str], dict[str, str]]

MAX_CHARS = 600  # a longer explanation is cut at a sentence end
MAX_TOKENS = 12000  # room for the model's own reasoning as well as the answer
# Papers per request: 15 in one reply sometimes ran out of room and was cut off (2026-11-09).
BATCH = 5
TIMEOUT = 120.0

EXPLAIN_SYSTEM = """\
You explain new AI research papers to a smart reader who follows AI news but is not a researcher.
For each paper write one or two short plain-English sentences: what they did, and why it matters or
what it could be used for. No jargon: if a technical term is unavoidable, say what it means in a
few words. Use only what the abstract says; do not invent results, numbers or names.
Answer with JSON only, one entry per paper, using each paper's id exactly as given:
{"papers": [{"id": "<id>", "plain": "<text>"}]}
"""


def explain_papers(store: Store, cfg: MonitoringConfig, ask: Ask, papers: list[Event]) -> int:
    """Explain the papers that have no note yet, `BATCH` to a request, and store the answers.
    Returns how many were saved. A batch whose `ask` raises saves nothing; the other batches are
    still saved, and then the first error goes up, so the next run tries the rest again."""
    known = store.paper_notes([p.id for p in papers])
    todo = list({p.id: p for p in papers if p.id not in known}.values())
    saved, error = 0, None
    for start in range(0, len(todo), BATCH):
        batch = todo[start : start + BATCH]
        try:
            answers = ask(EXPLAIN_SYSTEM, _user_message(batch))
        except Exception as exc:
            error = error or exc
            continue
        asked = {p.id for p in batch}
        notes = {}
        for cited, text in answers.items():
            text = _tidy(text) if isinstance(text, str) else ""
            paper_id = match_id(cited, asked)
            if paper_id and text:
                notes[paper_id] = text
        if notes:
            store.save_paper_notes(notes, cfg.papers.explain_model)
        saved += len(notes)
    if error:
        raise error
    return saved


def _user_message(papers: list[Event]) -> str:
    blocks = [f"id: {p.id}\ntitle: {p.title}\nabstract: {p.text or '(none)'}" for p in papers]
    return "\n\n".join(blocks)


def _tidy(text: str) -> str:
    """Collapse whitespace; cut a text over MAX_CHARS at its last sentence end within the limit
    (or, with none, at a word, marked with an ellipsis)."""
    text = " ".join(text.split())
    if len(text) <= MAX_CHARS:
        return text
    head = text[:MAX_CHARS]
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", head)]
    if ends:
        return head[: ends[-1]]
    return head[: MAX_CHARS - 1].rsplit(" ", 1)[0] + "…"


def deepseek_ask(
    settings: Settings, cfg: MonitoringConfig, client: httpx.Client | None = None
) -> Ask:
    """An `ask` that posts to DeepSeek's chat completions API (`ainews.deepseek`). A given
    `client` is used (for tests); otherwise each call opens its own."""
    key = settings.deepseek_api_key.get_secret_value() if settings.deepseek_api_key else ""
    if not key:
        raise ValueError("DEEPSEEK_API_KEY is not set")

    def ask(system: str, user: str) -> dict[str, str]:
        data = chat_json(
            key, system, user, url=cfg.papers.explain_api, model=cfg.papers.explain_model,
            max_tokens=MAX_TOKENS, timeout=TIMEOUT, client=client,
        )
        entries = data.get("papers")
        if not isinstance(entries, list):
            kind = type(entries).__name__
            raise ValueError(f"DeepSeek's answer did not parse: papers is a {kind}, not a list")
        return {
            str(e["id"]): e["plain"]
            for e in entries
            if isinstance(e, dict) and "id" in e and isinstance(e.get("plain"), str)
        }

    return ask

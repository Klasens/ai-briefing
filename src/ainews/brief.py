"""The morning brief: a page DeepSeek writes made from the day's collected items. Every line cites
the ids of the items it rests on, so the brief only reorders and explains what ainews collected.
"""

from __future__ import annotations

import html
import json
import logging
from collections.abc import Callable
from datetime import date, timedelta

from pydantic import BaseModel, ValidationError

from ainews.config import MonitoringConfig
from ainews.deepseek import chat_json, match_id
from ainews.digest import _lead_key, engagement, priority, window_end
from ainews.events import Event, EventKind
from ainews.settings import Settings
from ainews.sources.yc.batches import batch_name, launch_of
from ainews.store import Store

log = logging.getLogger("ainews.brief")

LAST_RUN_CURSOR = "brief:last_run"  # when the worker last built a brief, for catching up
YC_CAP = 40  # most YC candidates in one brief, so the company posts cannot crowd out the news
PAPER_CAP = 15  # most papers in one brief, the most upvoted
PAPERS_SOURCE = "Hugging Face Daily Papers"  # a paper's source when no organization claims it
SUMMARY_CHARS = 400
MAX_TOKENS = 32000  # room for the model's own reasoning as well as the answer
TIMEOUT = 300.0

# The system prompt. `{reader}` and `{interests}` are filled from `cfg.brief` by `system_prompt`.
BRIEF_SYSTEM = """\
You write the morning brief for one reader{reader}, who follows AI closely and builds with it. The
reader has about three minutes and cares most about
{interests}.
The reader wants to be meaningfully informed, not shown everything: a one-page read with enough
context to understand why each development matters, and a link to the source under every line.
Reading quality matters more than the number of entries.

You are given what was collected since yesterday's brief, one JSON object per line. Each has:
- id: the item's id, which you cite;
- kind: "article" (curated feeds: lab blogs, press, analysis, Hacker News), "post" (a viral post on
  X), "change" (a watched pricing, policy, terms or docs page changed), "yc" (a recent
  Y Combinator company: a launch, a feed post or a homepage change) or "paper" (a research paper
  from the day's Hugging Face Daily Papers: its source is the organization behind it, its summary
  the abstract and its engagement the community's upvotes);
- source, title and summary (the publisher's summary, the post's text, or the first lines of a
  change);
- engagement (a rough reach number), also (other outlets that ran the same link) and company (for
  yc items: name, batch and one-liner).

Rules:
- Use only these items. Add no facts, numbers, names or context that are not in them; if an item is
  thin, say less. Every entry lists in item_ids the ids it rests on, and only ids from the input.
  An entry with no ids, or with ids that are not in the input, is dropped before the reader sees it.
- A story reported by several sources is one story: write it once and cite all of them. Prefer the
  primary source's own words over an outlet's framing.
- Plain, direct sentences in your own words, not the outlet's headline. No hype, no exclamation
  marks, no filler.

Sections:
- top: the 5 to 7 developments that matter most today. For each: a plain headline, in summary two
  or three sentences on what happened, and in why one sentence on why it matters to this reader.
- glance: up to 8 one-line items worth knowing that did not make the top.
- changes: every meaningful change to a watched page (kind "change" only), in plain English: what
  changed and for whom (a new price, a shutdown date, a new policy clause), not the diff. Skip
  changes that are only layout, navigation, dates or wording with no effect.
- x: at most 3 posts (kind "post") that add something the articles do not.
- yc: at most 3 items of kind "yc" that are real news about a company: a launch, a product, a pivot,
  a homepage that now says something new. A YC company's homepage change belongs here, never under
  changes.
- research: at most 3 papers (kind "paper") worth knowing for this reader's interests. Each is one
  or two plain sentences: what the paper found, and why it matters. Cite the paper's id, and also
  the id of a lab's research post (kind "article") about the same work when there is one. An empty
  research section is fine.

Skip SEO and marketing posts (listicles, "best alternatives", calculators, glossary pages) and
trivial page changes. An empty section is fine; a short brief on a quiet day is right.

Answer with one JSON object only, every key present (an empty section is []):
{{"top": [{{"headline": "", "summary": "", "why": "", "item_ids": [""]}}],
 "glance": [{{"text": "", "item_ids": [""]}}], "changes": [same as glance], "x": [same],
 "yc": [same], "research": [same]}}
"""


class TopStory(BaseModel):
    headline: str
    summary: str
    why: str  # why it matters to the reader
    item_ids: list[str]


class Line(BaseModel):
    text: str
    item_ids: list[str]


class BriefOut(BaseModel):
    """What the model must return, and what the store keeps as a brief's payload."""

    top: list[TopStory]
    glance: list[Line]
    changes: list[Line]  # the watched pages: pricing, policy, terms, docs
    x: list[Line]
    yc: list[Line]
    research: list[Line] = []  # the day's papers; briefs stored before it existed have none


def _source(e: Event, feeds: dict[str, str]) -> str:
    """The feed's name, `@author` for an X post, or `page watch`."""
    for tag in e.tags:
        if tag.startswith("feed:"):
            feed = tag[5:]
            return feeds.get(feed, "company feed" if feed.startswith("yc-") else feed)
    if e.kind == EventKind.VIRAL_POST:
        return f"@{e.author}"
    return "page watch"


def _kind(e: Event) -> str:
    if "yc" in e.categories:
        return "yc"
    if e.kind == EventKind.PAPER:
        return "paper"
    if e.kind == EventKind.VIRAL_POST:
        return "post"
    if e.kind == EventKind.PAGE_CHANGED:
        return "change"
    return "article"


def _summary(e: Event) -> str:
    """The publisher's summary or the post's text on one line; for a change, its first 6 lines."""
    if e.kind == EventKind.PAGE_CHANGED:
        text = "\n".join([ln.strip() for ln in e.text.splitlines() if ln.strip()][:6])
    else:
        text = " ".join(e.text.split())
    return html.unescape(text)[:SUMMARY_CHARS]


def _rank(c: dict) -> tuple:
    return (c["priority"], -c["engagement"], -len(c["also"]), c["id"])


def brief_candidates(store: Store, cfg: MonitoringConfig, day: date) -> list[dict]:
    """The items the brief for `day` chooses from: the digest's window, one per canonical link,
    YC included. Launch HN items from batches outside `cfg.yc.batches` are left out, as on the YC
    tab. At most `YC_CAP` are YC (launches first, then newest) and at most `PAPER_CAP` are papers
    (most upvoted first). At most `cfg.brief.max_items` in all: the papers, then the rest with the
    highest (priority, engagement, outlets). Ordered by that, then id, with the papers last."""
    end = window_end(cfg, day)
    previous = store.digest_before(day.isoformat())
    start = previous["window_end"] if previous else end - timedelta(hours=24)
    feeds = {f.id: f.name for f in cfg.rss.feeds}
    batches = {batch_name(b) for b in cfg.yc.batches}
    companies = {f"yc-{c['slug']}": c for c in store.yc_companies()}
    by_name = {(c["name"].lower(), c["batch"]): key for key, c in companies.items()}

    groups: dict[str, list[Event]] = {}
    for e in store.seen_between(start, end):
        if "feed:yc-launches" in e.tags:
            # A launch carries no company id: keep it only from a configured batch, and link it
            # to its company by name, the way the YC tab does.
            name, batch = launch_of(e.title)
            if batch not in batches:
                continue
            key = by_name.get(((name or "").lower(), batch))
            if key and key not in e.companies:
                e.companies = [*e.companies, key]
        groups.setdefault(e.canonical_url, []).append(e)

    cands, yc, papers = [], [], []
    for events in groups.values():
        events.sort(key=_lead_key)
        lead = events[0]
        company = next(
            (
                " · ".join(filter(None, [row["name"], row["batch"], row["one_liner"]]))
                for row in (companies[k] for k in lead.companies if k in companies)
            ),
            "",
        )
        paper = lead.kind == EventKind.PAPER
        c = {
            "id": lead.id,
            "kind": _kind(lead),
            "source": (lead.author or PAPERS_SOURCE) if paper else _source(lead, feeds),
            "title": html.unescape(lead.title),
            "summary": _summary(lead),
            "engagement": lead.metrics.get("upvotes", 0) if paper else engagement(lead),
            "also": [_source(e, feeds) for e in events[1:]],
            "company": company if _kind(lead) == "yc" else "",
            "priority": priority(lead),
        }
        if paper:
            papers.append(c)
        elif c["kind"] == "yc":
            launch = "feed:yc-launches" in lead.tags
            yc.append((not launch, -lead.occurred_at.timestamp(), lead.id, c))
        else:
            cands.append(c)
    yc.sort(key=lambda t: t[:3])
    cands += [t[3] for t in yc[:YC_CAP]]
    papers = sorted(papers, key=lambda c: (-c["engagement"], c["id"]))
    papers = papers[: min(PAPER_CAP, cfg.brief.max_items)]
    cands = sorted(cands, key=_rank)[: cfg.brief.max_items - len(papers)] + papers
    for c in cands:
        del c["priority"]
    return cands


def system_prompt(cfg: MonitoringConfig) -> str:
    """`BRIEF_SYSTEM` with the reader's interests from the config filled in."""
    interests = cfg.brief.interests.strip() or "frontier AI, and what it changes for a builder"
    reader = f", {cfg.brief.reader.strip()}" if cfg.brief.reader.strip() else ""
    return BRIEF_SYSTEM.format(reader=reader, interests=interests)


def user_message(cands: list[dict]) -> str:
    """The candidates as the model sees them: one compact JSON object per line."""
    return "\n".join(json.dumps(c, ensure_ascii=False, separators=(",", ":")) for c in cands)


def _known_ids(ids: list[str], known: set[str]) -> list[str]:
    """The candidates the ids name (`match_id`: an id, or the unique start of one), in order, each
    once."""
    return list(dict.fromkeys(m for m in (match_id(i, known) for i in ids) if m))


def keep_honest(out: BriefOut, known: set[str]) -> BriefOut:
    """Drop every id that is not a candidate's, every entry left with no ids, and every top story
    without a headline. What remains rests only on items ainews collected."""
    top = []
    for t in out.top:
        ids = _known_ids(t.item_ids, known)
        if ids and t.headline.strip():
            top.append(TopStory(headline=t.headline, summary=t.summary, why=t.why, item_ids=ids))

    def lines(section: list[Line]) -> list[Line]:
        kept = []
        for ln in section:
            ids = _known_ids(ln.item_ids, known)
            if ids:
                kept.append(Line(text=ln.text, item_ids=ids))
        return kept

    return BriefOut(
        top=top,
        glance=lines(out.glance),
        changes=lines(out.changes),
        x=lines(out.x),
        yc=lines(out.yc),
        research=lines(out.research),
    )


def build_brief(
    store: Store,
    cfg: MonitoringConfig,
    day: date,
    ask: Callable[[str, str], BriefOut],
    model: str,
) -> dict:
    """Build and store the brief for `day`: the candidates go to `ask(system, user)`, the answer
    is kept honest, and the result is saved as the day's row. With no candidates the brief is empty
    and `ask` is not called. If `ask` raises, the day's row keeps the error and the exception goes
    on."""
    cands = brief_candidates(store, cfg, day)
    if not cands:
        payload = BriefOut(top=[], glance=[], changes=[], x=[], yc=[]).model_dump()
        store.save_brief(day.isoformat(), payload, model, 0)
        return payload
    try:
        out = ask(system_prompt(cfg), user_message(cands))
    except Exception as exc:
        first = (str(exc).splitlines() or [""])[0]
        store.save_brief(day.isoformat(), None, model, len(cands), f"{type(exc).__name__}: {first}")
        raise
    known = {c["id"] for c in cands}
    payload = keep_honest(out, known).model_dump()
    cited = [i for key in BriefOut.model_fields for e in getattr(out, key) for i in e.item_ids]
    unknown = [i for i in cited if match_id(i, known) is None]
    answered = sum(len(getattr(out, key)) for key in BriefOut.model_fields)
    kept = sum(len(v) for v in payload.values())
    if unknown:
        log.warning(
            "brief %s: %d of %d cited ids name no candidate (e.g. %s); %d of %d entries kept",
            day, len(unknown), len(cited), ", ".join(unknown[:3]), kept, answered,
        )
    if answered and not kept:
        # Every entry cited only items it was not given: a failure, not a quiet day.
        error = (f"every entry cited items it was not given ({len(unknown)} of {len(cited)} ids, "
                 f"e.g. {', '.join(unknown[:3])})")
        store.save_brief(day.isoformat(), None, model, len(cands), f"ValueError: {error}")
        raise ValueError(error)
    store.save_brief(day.isoformat(), payload, model, len(cands))
    return payload


SECTIONS = (
    ("glance", "At a glance"),
    ("research", "Research"),
    ("changes", "Page changes"),
    ("x", "On X"),
    ("yc", "YC"),
)


def render_text(row: dict, events: dict[str, Event]) -> str:
    """A stored brief row as plain text, each entry followed by the links of the items it cites.
    `events` maps item ids to their events; an id not found is shown as the id."""
    head = f"ainews brief {row['date']}: {row['model']}, {row['input_count']} candidates"
    if row["payload"] is None:
        return f"{head}\nfailed: {row['error'] or '(no message)'}"
    b = BriefOut.model_validate(row["payload"])

    def links(ids: list[str]) -> list[str]:
        return [f"  {events[i].url if i in events else i}" for i in ids]

    lines = [head]
    if b.top:
        lines += ["", "== Top =="]
    for t in b.top:
        lines += [f"- {t.headline}", f"  {t.summary}", f"  Why: {t.why}", *links(t.item_ids)]
    for key, title in SECTIONS:
        section = getattr(b, key)
        if section:
            lines += ["", f"== {title} =="]
        for ln in section:
            lines += [f"- {ln.text}", *links(ln.item_ids)]
    if len(lines) == 1:
        lines += ["", "nothing in this brief"]
    return "\n".join(lines)


def deepseek_ask(settings: Settings, cfg: MonitoringConfig) -> Callable[[str, str], BriefOut]:
    """An `ask` for `build_brief` that calls DeepSeek once and validates its JSON answer."""
    if not settings.deepseek_enabled:
        raise RuntimeError("DEEPSEEK_API_KEY is not set")
    key = settings.deepseek_api_key.get_secret_value()

    def ask(system: str, user: str) -> BriefOut:
        data = chat_json(
            key, system, user, url=cfg.brief.api, model=cfg.brief.model,
            max_tokens=MAX_TOKENS, timeout=TIMEOUT, effort=cfg.brief.effort,
        )
        try:
            return BriefOut.model_validate(data)
        except ValidationError as e:
            first = str(e).splitlines()[0]
            raise ValueError(f"DeepSeek's brief did not match the format: {first}") from None

    return ask

"""The reading pages: each day has six tabs, Home (the day's brief, DeepSeek's three-minute read of
what was collected, every line linked to the items it cites), News (the day's digest, stories
only), Research (the day's Hugging Face papers, most upvoted first, and the labs' research posts),
Posts (the day's X posts, most liked first), YC (the day's launches, posts and site changes from
the recent YC batches) and Changes (the watched pricing, policy and docs pages that changed, with
their diffs); the Archive keeps all six for every past day.

Each page is set as a daily paper: a masthead with the edition's number and date, the six tabs,
and an edition bar (a week of days, the day before and after, the Archive) that keeps to the same
tab; Home leads with the brief and ends with the rest of its day from the other tabs.

Server-rendered with FastAPI and Jinja2, one CSS file, no JavaScript. The reader opens the store
read-only for each request and builds nothing: digests and briefs come from the tables the worker
fills, and Posts is a plain query. Every title and text is escaped by the templates. What is not
working is kept off the pages: `ainews status`, the worker's log and `/healthz` say it.
"""

from __future__ import annotations

import base64
import binascii
import html
import logging
import re
import secrets
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from ainews.brief import PAPERS_SOURCE, BriefOut
from ainews.config import MonitoringConfig
from ainews.digest import Digest, Item, excerpt, load_digest, priority
from ainews.digest import engagement as engagement_score
from ainews.events import Event, EventKind
from ainews.health import Health, check
from ainews.settings import Settings
from ainews.sources.web.collector import parse_diff_line
from ainews.sources.yc.batches import batch_name, launch_of
from ainews.store import Store

log = logging.getLogger("ainews.reader")

HERE = Path(__file__).parent
PAGE_SIZE = 50
DIFF_LINES = 6  # how much of a page change is shown before the link
PAGE_EXCERPT = 110  # about three lines at 17px on a 360px phone; the text digest keeps 280
GIST_CHARS = 240  # a paper's gist: its abstract's first sentence, at most this long
SECTION_TITLES = {
    "announcements": "Announcements",
    "changes": "Page changes",
    "news": "News",
    "analysis": "Analysis",
    "community": "Community",
    "x": "On X",
}
YC_SECTIONS = [("launches", "Launches"), ("posts", "Company posts"), ("changes", "Site changes")]
STRIP_DAYS = 7  # the edition bar's days: a week fits a 360px phone without scrolling
EDGE = timedelta(days=STRIP_DAYS)  # a day this close to date.min or date.max is no day
OVERVIEW_STORIES = 5  # Home's look at the rest of the day: the digest's first stories
OVERVIEW_PAPERS = 3  # and its most upvoted papers
LATEST = {"home": "/", "news": "/news", "research": "/research", "posts": "/posts", "yc": "/yc",
          "changes": "/changes"}


ANALYTICS_SERVED = {"kit.js": "text/javascript", "config.json": "application/json"}
ANALYTICS_FILES = (*ANALYTICS_SERVED, "privacy.html")
ANALYTICS_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _analytics_files(folder: Path | None) -> dict[str, bytes]:
    """The analytics files a deployment put in `folder`, by name; none when it is unset. A set
    folder without `kit.js` turns nothing on and is logged, so the reader still serves."""
    if folder is None:
        return {}
    if not ANALYTICS_NAME.fullmatch(folder.name):
        log.warning("analytics off: AINEWS_ANALYTICS_DIR %s: name its folder with a-z, 0-9 and -",
                    folder)
        return {}
    found = {n: (folder / n).read_bytes() for n in ANALYTICS_FILES if (folder / n).is_file()}
    if "kit.js" not in found:
        log.warning("analytics off: AINEWS_ANALYTICS_DIR %s holds no kit.js", folder)
        return {}
    return found


def create_app(
    db_path: Path | str, config: MonitoringConfig, settings: Settings | None = None
) -> FastAPI:
    settings = settings or Settings()
    app = FastAPI(title="ainews", docs_url=None, redoc_url=None, openapi_url=None)
    if settings.ainews_reader_user and settings.ainews_reader_password:
        _require_password(app, settings.ainews_reader_user,
                          settings.ainews_reader_password.get_secret_value())
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    style = (HERE / "style.css").read_text()
    analytics = _analytics_files(settings.ainews_analytics_dir)
    # Served under the folder's own name (/analytics/kit.js for a folder named `analytics`).
    prefix = f"/{settings.ainews_analytics_dir.name}" if analytics else "/analytics"
    templates.env.globals["analytics"] = f"{prefix}/kit.js" if "kit.js" in analytics else ""
    templates.env.globals["privacy"] = "privacy.html" in analytics
    tz = ZoneInfo(config.digest.timezone)
    feeds = {f.id: f.name for f in config.rss.feeds}
    companies = {c.id: c.name for c in config.companies}
    feed_company = {f.id: f.company for f in config.rss.feeds if f.company}

    # -- helpers the templates use ------------------------------------------------------------

    def when(moment: datetime) -> str:
        """`09:12` today, `yesterday 22:40`, else `Thu 16 Oct`: enough to place an item."""
        local = moment.astimezone(tz)
        today = datetime.now(tz).date()
        if local.date() == today:
            return f"{local:%H:%M}"
        if local.date() == today - timedelta(days=1):
            return f"yesterday {local:%H:%M}"
        return f"{local:%a %d %b}"

    def source_name(e: Event) -> str:
        for tag in e.tags:
            if tag.startswith("feed:"):
                if tag[5:] not in feeds and tag[5:].startswith("yc-"):
                    return "company feed"  # one of the discovered YC company feeds
                return feeds.get(tag[5:], tag[5:])
        if e.kind == EventKind.VIRAL_POST and e.author:
            return f"@{e.author}"
        if e.kind == EventKind.PAPER:
            return e.author or PAPERS_SOURCE  # the organization behind it
        return {"x": "X", "web": "page watch"}.get(e.source.value, e.source.value)

    def source_key(e: Event) -> str:
        """What `?source=` takes for this event: its feed id, else its source."""
        for tag in e.tags:
            if tag.startswith("feed:"):
                return tag[5:]
        return e.source.value

    def company_names(e: Event) -> list[tuple[str, str]]:
        """The event's companies, less the one its feed is already named after."""
        own = feed_company.get(source_key(e))
        return [
            (c, companies.get(c, c))
            for c in e.companies
            if c != own and not c.startswith("yc-")  # a YC company gets its own line on YC
        ]

    def engagement(e: Event) -> str:
        if "points" in e.metrics:
            return f"{_compact(e.metrics['points'])} points"
        if "like_count" in e.metrics:
            return f"{_compact(e.metrics['like_count'])} likes"
        return ""

    def also_on(item: Item) -> list[str]:
        """`Hacker News · 412 points` for each other place the story turned up."""
        return [" · ".join(filter(None, [source_name(a), engagement(a)])) for a in item.also]

    def diff_head(e: Event) -> list[tuple[str, str]]:
        """The first lines of a page change, each with its class: `del` for a removed line,
        `add` for an added one, `""` for anything else. Both `-`/`+` and changedetection's
        `(removed)`/`(added)` markers are read (`parse_diff_line`); a marker is shown as `- `/`+ `,
        a `-`/`+` line as it is. The template escapes the text."""
        if e.kind != EventKind.PAGE_CHANGED or not e.text.strip():
            return []
        lines = [ln.rstrip() for ln in e.text.splitlines() if ln.strip()]
        head = lines[:DIFF_LINES]
        if len(lines) > DIFF_LINES:
            head.append("…")
        sign = {"del": "- ", "add": "+ "}
        out = []
        for ln in head:
            cls, text = parse_diff_line(ln)
            # already `-`/`+`: shown as written, spacing kept
            text = ln if ln.startswith(("-", "+")) else sign.get(cls, "") + text
            out.append((cls, text[:200]))
        return out

    def post_text(e: Event) -> str:
        """The rest of an X post: what its title (the first line) did not already say."""
        if e.kind != EventKind.VIRAL_POST:
            return ""
        lines = e.text.strip().splitlines()
        if lines and lines[0].strip() == e.title.split(": ", 1)[-1]:
            lines = lines[1:]
        text = html.unescape("\n".join(lines).strip())  # X sends &amp; and the like
        return text[:400] + ("…" if len(text) > 400 else "")

    def title_of(e: Event) -> str:
        """The title as it reads; X post text arrives with HTML entities already in it."""
        return html.unescape(e.title) if e.kind == EventKind.VIRAL_POST else e.title

    def seen_days(ids: list[str], events: dict[str, Event]) -> list[str]:
        """The local days the cited items were first seen, for links to that day's Changes."""
        return sorted({
            events[i].observed_at.astimezone(tz).date().isoformat() for i in ids if i in events
        })

    templates.env.globals.update(
        when=when,
        source_name=source_name,
        source_key=source_key,
        company_names=company_names,
        engagement=engagement,
        also_on=also_on,
        diff_head=diff_head,
        post_text=post_text,
        title_of=title_of,
        seen_days=seen_days,
        excerpt=lambda e: excerpt(e, PAGE_EXCERPT),
        section_title=lambda name: SECTION_TITLES.get(name, name),
    )

    def open_store() -> Store | None:
        if not Path(db_path).exists():
            return None
        return Store(db_path, readonly=True)

    def health() -> Health:
        """What is wrong now; nothing is said before the worker has made the store."""
        store = open_store()
        if store is None:
            return Health()
        with store:
            return check(store, config, settings, datetime.now(UTC))

    def render(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
        ctx.setdefault("edition", None)
        ctx.setdefault("today", datetime.now(tz).date())
        return templates.TemplateResponse(request, name, ctx, status_code=status)

    def read_digest(day: date | None) -> Digest | None:
        store = open_store()
        if store is None:
            return None
        with store:
            return load_digest(store, day)

    def digest_count(d: Digest) -> int:
        return sum(len(s.items) for s in d.sections)

    # -- one New York day of each tab --------------------------------------------------------

    def parse_day(day: str | None) -> date | None:
        """A day from a URL; one that is not a date, or so near either end of the calendar that
        the edition bar's week around it cannot be counted, is no day."""
        try:
            d = date.fromisoformat(day) if day else None
        except ValueError:
            return None
        if d is not None and not (date.min + EDGE <= d <= date.max - EDGE):
            return None
        return d

    def seen_on(store: Store, d: date) -> list[Event]:
        start = datetime.combine(d, datetime.min.time(), tzinfo=tz)
        return store.seen_between(start, start + timedelta(days=1))

    def posts_on(store: Store, d: date) -> list[Event]:
        return [e for e in seen_on(store, d) if e.source == "x"]

    def yc_on(store: Store, d: date) -> list[Event]:
        return [e for e in seen_on(store, d) if "yc" in e.categories]

    def changes_on(store: Store, d: date) -> list[Event]:
        """The watched pages that changed; YC homepages are on the YC tab."""
        return [
            e for e in seen_on(store, d)
            if e.kind == EventKind.PAGE_CHANGED and "yc" not in e.categories
        ]

    def papers_on(store: Store, d: date) -> list[Event]:
        """A paper's day is its Hugging Face listing (`occurred_at`), most upvoted first."""
        start = datetime.combine(d, datetime.min.time(), tzinfo=tz)
        papers = store.query(since=start, until=start + timedelta(days=1), source="papers",
                             limit=1000)
        papers.sort(key=lambda e: (-e.metrics.get("upvotes", 0), e.occurred_at, e.id))
        return papers

    def find_day(store: Store | None, asked: date | None, on) -> tuple[date, list[Event]]:
        """The asked day and what `on` finds there; with no day asked, today or the most recent
        of the last week that has anything."""
        shown = asked or datetime.now(tz).date()
        if store is None:
            return shown, []
        for back in range(1 if asked else 7):
            d = shown - timedelta(days=back)
            found = on(store, d)
            if found:
                return d, found
        return shown, []

    def yc_kept(store: Store, found: list[Event]) -> tuple[list[Event], dict]:
        """Launch HN covers every YC batch; keep the launches from the configured ones and link
        each to its company by name, since a launch carries no company id.
        Also returns the known companies, by `yc-<slug>`."""
        if not found:
            return [], {}
        known = {f"yc-{c['slug']}": c for c in store.yc_companies()}
        batches = {batch_name(b) for b in config.yc.batches}
        by_name = {(c["name"].lower(), c["batch"]): key for key, c in known.items()}
        kept = []
        for e in found:
            if "feed:yc-launches" in e.tags:
                name, batch = launch_of(e.title)
                if batch not in batches:
                    continue
                key = by_name.get(((name or "").lower(), batch))
                if key and key not in e.companies:
                    e.companies = [*e.companies, key]
            kept.append(e)
        return kept, known

    def day_links(tab: str, shown: date) -> tuple[str, str | None]:
        """A day tab's earlier and later day; the later one is the plain tab once it is today."""
        today_ = datetime.now(tz).date()
        nxt = shown + timedelta(days=1)
        older = f"/{tab}?day={shown - timedelta(days=1)}"
        newer = None if shown >= today_ else (f"/{tab}" if nxt >= today_ else f"/{tab}?day={nxt}")
        return older, newer

    # -- the edition bar ----------------------------------------------------------------------

    def day_href(tab: str, d: date | str) -> str:
        return {"home": f"/brief/{d}", "news": f"/digest/{d}"}.get(tab, f"/{tab}?day={d}")

    def edition_nav(
        tab: str, shown: date, dated: bool, older: str | None = None, newer: str | None = None
    ) -> dict:
        """What the edition bar shows for `tab` on `shown`: a week of days around it, each a link
        to the same tab on that day, the day before and after, and its number among the days
        with a digest or a brief. Home and News step between the days that have a brief row or
        a digest (a day without one is shown, unlinked); the other tabs step a calendar day,
        through `older` and `newer`."""
        days: dict[str, dict] = {}
        store = open_store()
        if store is not None:
            with store:
                days = store.edition_days()
        own = {"home": "brief", "news": "digest"}.get(tab)

        def has(d: str) -> bool:
            return own is None or days.get(d, {}).get(own, False)

        today_ = datetime.now(tz).date()
        end = max(shown, min(today_, shown + timedelta(days=STRIP_DAYS // 2)))
        strip = []
        for back in range(STRIP_DAYS - 1, -1, -1):
            d = end - timedelta(days=back)
            strip.append({
                "date": d,
                "href": day_href(tab, d) if has(d.isoformat()) else None,
                "current": d == shown,
                "edition": d.isoformat() in days,
            })
        if own:
            mine = sorted(d for d in days if has(d))
            before = [d for d in mine if d < shown.isoformat()]
            after = [d for d in mine if d > shown.isoformat()]
            prev = (day_href(tab, before[-1]), date.fromisoformat(before[-1])) if before else None
            nxt = (day_href(tab, after[0]), date.fromisoformat(after[0])) if after else None
        else:
            prev = (older, shown - timedelta(days=1)) if older else None
            nxt = (newer, shown + timedelta(days=1)) if newer else None
        ordered = sorted(days)
        return {
            "day": shown,
            "strip": strip,
            "older": prev,
            "newer": nxt,
            "number": ordered.index(shown.isoformat()) + 1 if shown.isoformat() in days else None,
            "latest": LATEST[tab] if dated else None,
        }

    def overview(day: date) -> dict:
        """The rest of `day` for Home, from the same queries as the tabs: the digest's first
        stories, the most upvoted papers, and the posts, YC items and page changes, each with
        its count and a link to its tab on that day."""
        out = {"digest": False, "news": [], "news_count": 0, "papers": [], "papers_count": 0,
               "posts": [], "yc": [], "changes": []}
        store = open_store()
        if store is None:
            return out
        with store:
            d = load_digest(store, day)
            if d is not None:
                out["digest"] = True
                stories = [i for s in d.sections if s.name not in ("x", "changes") for i in s.items]
                out["news"], out["news_count"] = stories[:OVERVIEW_STORIES], len(stories)
            papers = papers_on(store, day)
            out["papers"] = [_paper(e) for e in papers[:OVERVIEW_PAPERS]]
            out["papers_count"] = len(papers)
            out["posts"] = sorted(posts_on(store, day), key=lambda e: (-engagement_score(e), e.id))
            out["yc"] = list(reversed(yc_kept(store, yc_on(store, day))[0]))
            out["changes"] = list(reversed(changes_on(store, day)))
        return out

    # -- routes -------------------------------------------------------------------------------

    @app.get("/style.css", include_in_schema=False)
    def stylesheet() -> Response:
        return Response(style, media_type="text/css", headers={"Cache-Control": "max-age=3600"})

    @app.get(prefix + "/{name}", include_in_schema=False)
    def analytics_file(name: str) -> Response:
        """The deployment's analytics script and its settings, read once at start; 404 when off."""
        if name not in ANALYTICS_SERVED or name not in analytics:
            return Response("Not Found", status_code=404, media_type="text/plain")
        return Response(analytics[name], media_type=ANALYTICS_SERVED[name],
                        headers={"Cache-Control": "max-age=300"})

    @app.get("/privacy", response_class=HTMLResponse)
    def privacy(request: Request):
        """The deployment's own analytics disclosure, when it gave one."""
        if "privacy.html" not in analytics:
            return Response("Not Found", status_code=404, media_type="text/plain")
        body = Markup(analytics["privacy.html"].decode("utf-8"))
        return render(request, "privacy.html", title="Privacy", tab="privacy", body=body)

    def news_page(request: Request, d: Digest | None, day: date | None) -> HTMLResponse:
        """A day's digest as stories only: no X section (Posts has it) and no page changes
        (Changes has them). `day` is set for a past day."""
        if d is not None:
            d.sections = [sec for sec in d.sections if sec.name not in ("x", "changes")]
        title = "News" if day is None else f"News, {day.isoformat()}"
        shown = d.date if d else datetime.now(tz).date()
        return render(request, "digest.html", digest=d, title=title, tab="news", nav_day=day,
                      count=digest_count(d) if d else 0,
                      edition=edition_nav("news", shown, day is not None))

    def brief_page(request: Request, day: date | None, asked: bool) -> HTMLResponse:
        """The brief for `day`, or with no day the newest one that was built. A failed row shows
        its error; a missing one says so and points to News. Each cited id is looked up in the
        store, so every link carries the item's own title, URL and source. Below the brief, the
        rest of that day from the other tabs."""
        row, brief, events = None, None, {}
        store = open_store()
        if store is not None:
            with store:
                row = store.get_brief(day.isoformat() if day else None)
                if row and row["payload"] is not None:
                    brief = BriefOut.model_validate(row["payload"])
                    ids = [i for t in brief.top for i in t.item_ids]
                    for key in ("glance", "research", "changes", "x", "yc"):
                        ids += [i for ln in getattr(brief, key) for i in ln.item_ids]
                    events = store.get_many(list(dict.fromkeys(ids)))
        shown = date.fromisoformat(row["date"]) if row else day
        on = shown or datetime.now(tz).date()
        return render(
            request,
            "brief.html",
            status=404 if asked and row is None else 200,
            title="Home" if not asked else f"Home, {day.isoformat()}",
            tab="home",
            nav_day=day if asked else None,
            day=shown,
            due=config.brief.time,
            row=row,
            brief=brief,
            events=events,
            generated=row["generated_at"].astimezone(tz) if row else None,
            more=overview(on),
            on=on,
            edition=edition_nav("home", on, asked),
        )

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        return brief_page(request, None, False)

    @app.get("/brief/{day}", response_class=HTMLResponse)
    def past_brief(request: Request, day: str):
        parsed = parse_day(day)
        if parsed is None:
            return render(request, "missing.html", status=404, title="No brief", day=day,
                          what="brief", tab="home", nav_day=None)
        return brief_page(request, parsed, True)

    @app.get("/news", response_class=HTMLResponse)
    def news(request: Request):
        return news_page(request, read_digest(None), None)

    @app.get("/digest/{day}", response_class=HTMLResponse)
    def past_digest(request: Request, day: str):
        parsed = parse_day(day)
        d = read_digest(parsed) if parsed else None
        if d is None:
            return render(request, "missing.html", status=404, title="No digest", day=day,
                          what="digest", tab="news", nav_day=parsed,
                          edition=edition_nav("news", parsed, True) if parsed else None)
        return news_page(request, d, parsed)

    @app.get("/latest", include_in_schema=False)
    def old_list() -> RedirectResponse:
        """The newest-first list is gone; old links land on News."""
        return RedirectResponse("/news", status_code=301)

    @app.get("/posts", response_class=HTMLResponse)
    def posts(request: Request, day: str | None = None):
        """The X posts collected on one New York day (each morning's sweep), most engaged first.
        With no day given: today, or the most recent of the last week that has posts."""
        asked = parse_day(day)
        store = open_store()
        if store is None:
            shown, found = find_day(None, asked, posts_on)
        else:
            with store:
                shown, found = find_day(store, asked, posts_on)
        found.sort(key=lambda e: (-engagement_score(e), e.id))
        older, newer = day_links("posts", shown)
        return render(
            request,
            "stream.html",
            title="Posts" if asked is None else f"Posts, {shown.isoformat()}",
            tab="posts",
            nav_day=asked,
            heading="Posts",
            kicker="From X",
            lede=f"{len(found)} post{'' if len(found) == 1 else 's'} on X that crossed the bar,"
            " most liked first.",
            items=[Item(lead=e) for e in found],
            older=older,
            newer=newer,
            edition=edition_nav("posts", shown, asked is not None, older, newer),
        )

    @app.get("/yc", response_class=HTMLResponse)
    def yc(request: Request, day: str | None = None):
        """The YC events first seen on one New York day, in launches, company posts and site
        changes, newest first. With no day given: today, or the most recent of the last week
        that has YC items. An item linked to a company carries its name, batch and one-liner."""
        asked = parse_day(day)
        known: dict = {}
        store = open_store()
        if store is None:
            shown, found = find_day(None, asked, yc_on)
        else:
            with store:
                shown, found = find_day(store, asked, yc_on)
                found, known = yc_kept(store, found)
        found.reverse()  # seen_between is oldest first
        sections: dict[str, list[Item]] = {key: [] for key, _ in YC_SECTIONS}
        for e in found:
            if "feed:yc-launches" in e.tags:
                key = "launches"
            elif e.kind == EventKind.PAGE_CHANGED:
                key = "changes"
            else:
                key = "posts"
            sections[key].append(Item(lead=e))
        lines = {}
        for e in found:
            for c in e.companies:
                if c in known:
                    row = known[c]
                    lines[e.id] = " · ".join(
                        filter(None, [row["name"], row["batch"], row["one_liner"]])
                    )
                    break
        older, newer = day_links("yc", shown)
        return render(
            request,
            "yc.html",
            title="YC" if asked is None else f"YC, {shown.isoformat()}",
            tab="yc",
            nav_day=asked,
            heading="YC",
            count=len(found),
            sections=[(label, sections[key]) for key, label in YC_SECTIONS if sections[key]],
            yc_lines=lines,
            older=older,
            newer=newer,
            edition=edition_nav("yc", shown, asked is not None, older, newer),
        )

    @app.get("/research", response_class=HTMLResponse)
    def research(request: Request, day: str | None = None):
        """The papers listed on one New York day, most upvoted first, at most `papers.show`,
        then the labs' research posts first seen that day, newest first. A paper's day is its
        Hugging Face listing (`occurred_at`), so a backfilled day shows its own papers. With no
        day given: today, or the most recent of the last week that has papers."""
        asked = parse_day(day)
        posts, notes = [], {}
        store = open_store()
        if store is None:
            shown, papers = find_day(None, asked, papers_on)
        else:
            with store:
                shown, papers = find_day(store, asked, papers_on)
                posts = [
                    e for e in seen_on(store, shown)
                    if e.kind == EventKind.ARTICLE and "research" in e.categories
                ]
                notes = store.paper_notes([e.id for e in papers[: config.papers.show]])
        more = max(0, len(papers) - config.papers.show)
        posts.reverse()  # seen_between is oldest first
        older, newer = day_links("research", shown)
        return render(
            request,
            "research.html",
            title="Research" if asked is None else f"Research, {shown.isoformat()}",
            tab="research",
            nav_day=asked,
            heading="Research",
            papers=[_paper(e, notes.get(e.id)) for e in papers[: config.papers.show]],
            listed=len(papers),
            more=more,
            hf_day=f"https://huggingface.co/papers/date/{shown.isoformat()}",
            posts=[Item(lead=e) for e in posts],
            older=older,
            newer=newer,
            edition=edition_nav("research", shown, asked is not None, older, newer),
        )

    @app.get("/changes", response_class=HTMLResponse)
    def changes(request: Request, day: str | None = None):
        """The watched pages (pricing, policy, terms, docs) that changed on one New York day,
        newest first, with their diffs. YC homepages are on the YC tab. With no day given:
        today, or the most recent of the last week that has a change."""
        asked = parse_day(day)
        store = open_store()
        if store is None:
            shown, found = find_day(None, asked, changes_on)
        else:
            with store:
                shown, found = find_day(store, asked, changes_on)
        found.reverse()  # seen_between is oldest first
        older, newer = day_links("changes", shown)
        return render(
            request,
            "stream.html",
            title="Changes" if asked is None else f"Changes, {shown.isoformat()}",
            tab="changes",
            nav_day=asked,
            heading="Changes",
            kicker="Watched pages",
            lede=f"{len(found)} watched page{'' if len(found) == 1 else 's'} changed:"
            " pricing, policy, terms and docs.",
            items=[Item(lead=e) for e in found],
            older=older,
            newer=newer,
            edition=edition_nav("changes", shown, asked is not None, older, newer),
        )

    @app.get("/archive", response_class=HTMLResponse)
    def archive(request: Request):
        """Every day with a digest or a brief, newest first, by month: the day's lead headline
        when its brief was built (or that it failed), Home when the day has a brief row, News
        when it has a digest, and the other tabs always."""
        store = open_store()
        days: dict[str, dict] = {}
        if store is not None:
            with store:
                for d in store.list_digests():
                    days[d["date"]] = {"date": d["date"], "count": d["count"], "brief": False,
                                       "lead": None, "failed": False}
                for b in store.list_briefs():
                    row = days.setdefault(b["date"], {"date": b["date"], "count": None,
                                                      "lead": None, "failed": False})
                    row["brief"] = True
                    top = (b["payload"] or {}).get("top") or []
                    row["lead"] = top[0]["headline"] if top else None
                    row["failed"] = b["payload"] is None
        rows = sorted(days.values(), key=lambda d: d["date"], reverse=True)
        months: list[tuple[str, list[dict]]] = []
        for r in rows:
            r["day"] = date.fromisoformat(r["date"])
            label = r["day"].strftime("%B %Y")
            if not months or months[-1][0] != label:
                months.append((label, []))
            months[-1][1].append(r)
        return render(request, "archive.html", title="Archive", tab="archive", days=rows,
                      months=months)

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        """Always 200, so the container stays healthy; `status` says whether to trust it."""
        h = health()
        events = digests = 0
        store = open_store()
        if store is not None:
            with store:
                events = store.count()
                digests = store.conn.execute("SELECT COUNT(*) FROM digests").fetchone()[0]
        return JSONResponse({
            "status": "ok" if h.ok else "degraded",
            "events": events,
            "digests": digests,
            "revision": settings.ainews_revision,
            "problems": h.problems,
            "notes": h.notes,
        })

    return app


def _require_password(app: FastAPI, user: str, password: str) -> None:
    """Every request, the health check included, must carry this username and password (HTTP
    Basic); anything else gets a 401 that asks the browser for them."""
    want = f"{user}:{password}".encode()

    @app.middleware("http")
    async def check(request: Request, call_next):
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        try:
            got = base64.b64decode(given, validate=True) if scheme.lower() == "basic" else b""
        except (binascii.Error, ValueError):
            got = b""
        if secrets.compare_digest(got, want):
            return await call_next(request)
        return Response("Sign in to read AI Briefing.", status_code=401,
                        headers={"WWW-Authenticate": 'Basic realm="AI News", charset="UTF-8"'})


def _group(events: list[Event]) -> list[Item]:
    """One item per canonical link, in the order the first of its events appears. The lead is
    the most important event (lowest priority number, then earliest), like the digest."""
    by_url: dict[str, list[Event]] = {}
    for e in events:
        by_url.setdefault(e.canonical_url, []).append(e)
    items = []
    for group in by_url.values():
        group.sort(key=lambda e: (priority(e), e.occurred_at, e.id))
        items.append(Item(lead=group[0], also=group[1:]))
    return items


def _paper(e: Event, plain: str | None = None) -> dict:
    """What the Research tab shows of a paper: its Hugging Face link and title, a line of who
    and how many, its plain-English note (or, without one, the gist), and links to read it.
    The template escapes the text."""
    upvotes, comments = e.metrics.get("upvotes"), e.metrics.get("comments")
    meta = " · ".join(filter(None, [
        e.author,
        f"{upvotes} upvote{'' if upvotes == 1 else 's'}" if upvotes is not None else "",
        f"{comments} comment{'' if comments == 1 else 's'}" if comments is not None else "",
    ]))
    arxiv = e.raw.get("arxiv_id") or e.source_id
    links = [("arXiv", f"https://arxiv.org/abs/{arxiv}"), ("PDF", f"https://arxiv.org/pdf/{arxiv}")]
    if e.raw.get("project_page"):
        links.append(("Project", e.raw["project_page"]))
    return {"title": e.title, "url": e.url, "meta": meta, "plain": plain or "",
            "gist": "" if plain else _gist(e.text), "links": links}


def _gist(text: str) -> str:
    """The first sentence of an abstract, at most `GIST_CHARS` characters."""
    flat = " ".join(text.split())
    m = re.match(r"(.+?[.!?])(?=\s|$)", flat)
    first = m.group(1) if m else flat
    if len(first) > GIST_CHARS:
        first = first[: GIST_CHARS - 1].rstrip() + "…"
    return first


def _compact(n: int) -> str:
    """`412`, `1.2k`, `15k`: a count a thumb can read."""
    if n < 1000:
        return str(n)
    if n < 10_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return f"{n // 1000}k"

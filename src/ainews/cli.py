"""ainews command line. `ainews --help` lists commands."""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from ainews.brief import LAST_RUN_CURSOR as BRIEF_LAST_RUN
from ainews.brief import brief_candidates, build_brief, user_message
from ainews.brief import deepseek_ask as brief_ask
from ainews.brief import render_text as render_brief
from ainews.config import MonitoringConfig, load_config
from ainews.digest import LAST_RUN_CURSOR as DIGEST_LAST_RUN
from ainews.digest import build_digest, load_digest, render_text
from ainews.explain import deepseek_ask, explain_papers
from ainews.health import check, last_successes
from ainews.notify import (
    current_problems,
    notify_digest,
    notify_failure,
    notify_test,
    push_pending,
)
from ainews.scheduler import DailyAt, Every, Job, missed_slot, run_forever, utcnow
from ainews.settings import Settings
from ainews.sources.papers import collect_papers, shown_papers
from ainews.sources.rss.collector import RssCollector
from ainews.sources.web.client import ChangeDetectionClient
from ainews.sources.web.collector import collect_web
from ainews.sources.web.sync import sync_watches
from ainews.sources.x.client import XClient
from ainews.sources.x.collector import collect_x, last_run
from ainews.sources.x.query import build_queries
from ainews.sources.yc.companies import refresh_companies
from ainews.sources.yc.feeds import collect_yc_feeds, discover_all, in_batches
from ainews.sources.yc.watches import sync_yc_watches
from ainews.store import Store

log = logging.getLogger("ainews")

X_COST_PER_POST_USD = 0.005  # "Posts: Read", pay-per-use, checked 2026-10-16
YC_FEEDS_AT = DailyAt((time(6, 30),), "America/New_York")
PAPERS_TZ = ZoneInfo("America/New_York")  # the day a paper is listed on, as Research shows it


def _web_client(s: Settings) -> ChangeDetectionClient:
    if not s.changedetection_enabled:
        sys.exit("CHANGEDETECTION_API_KEY is not set (changedetection UI -> Settings -> API)")
    key = s.changedetection_api_key.get_secret_value()
    return ChangeDetectionClient(s.changedetection_url, key)


def _x_client(s: Settings) -> XClient:
    if not s.x_enabled:
        sys.exit("X_BEARER_TOKEN is not set; `ainews x queries` works without it")
    return XClient(s.x_api_base_url, s.x_bearer_token.get_secret_value())


def cmd_check(s: Settings, cfg: MonitoringConfig, _args) -> int:
    pages = sum(len(c.pages) for c in cfg.companies)
    queries = build_queries(cfg)
    print(f"config ok: {len(cfg.companies)} companies, {pages} pages, {len(queries)} X queries")
    print(
        f"changedetection: {'configured' if s.changedetection_enabled else 'no API key'}"
        f" at {s.changedetection_url}"
    )
    if not cfg.x.enabled:
        print("X: disabled in config")
    elif s.x_enabled:
        print("X: on (X_BEARER_TOKEN set)")
    else:
        print("X: off (no X_BEARER_TOKEN)")
    sched = cfg.x.schedule
    times = ", ".join(t.strftime("%H:%M") for t in sched.times)
    hours = cfg.x.lookback.total_seconds() / 3600
    print(f"X schedule: daily at {times} {sched.timezone}, searching the last {hours:g}h")
    cap = cfg.x.monthly_post_budget * X_COST_PER_POST_USD
    print(f"X monthly budget: {cfg.x.monthly_post_budget} posts, at most ${cap:.2f}")
    rss = cfg.rss
    print(f"RSS: {'enabled' if rss.enabled else 'disabled'}, {len(rss.feeds)} feeds")
    for f in rss.feeds:
        every = (f.interval or rss.default_interval).total_seconds() / 60
        print(f"  [{f.id}] p{f.priority} {f.category:<13} every {every:g}m  {f.url}")
    dg = cfg.digest
    state = f"daily at {dg.time:%H:%M} {dg.timezone}" if dg.enabled else "disabled"
    print(f"digest: {state}, at most {dg.max_items} items")
    if s.ntfy_enabled:
        url = s.ainews_public_url
        link = f", links to {url}" if url else ", no link (AINEWS_PUBLIC_URL unset)"
        print(f"ntfy: configured, {s.ntfy_url}/{s.ntfy_topic}{link}")
    else:
        print("ntfy: not configured (NTFY_URL and NTFY_TOPIC); no morning push")
    return 0


def cmd_status(s: Settings, cfg: MonitoringConfig, _args) -> int:
    now = utcnow()
    with Store(s.ainews_db_path) as store:
        h = check(store, cfg, s, now)
        ok_at = last_successes(store, ZoneInfo(cfg.digest.timezone), now)
    for p in h.problems:
        print(f"problem: {p}")
    if h.ok:
        print("no problems")
    for n in h.notes:
        print(f"note: {n}")
    for job, at in ok_at.items():
        print(f"last success: {job} {at}")
    if not ok_at:
        print("no job has succeeded yet")
    return 0 if h.ok else 1


def cmd_web_sync(s, cfg, args) -> int:
    report = sync_watches(_web_client(s), cfg, dry_run=args.dry_run)
    verbs = {"created": "create", "updated": "update", "paused": "pause"}
    for label, verb in verbs.items():
        for url in getattr(report, label):
            print(f"{'would ' + verb if args.dry_run else label}: {url}")
    print(f"{len(report.unchanged)} unchanged")
    return 0


def cmd_web_collect(s, cfg, _args) -> int:
    with Store(s.ainews_db_path) as store:
        print(f"{collect_web(_web_client(s), store, cfg)} new page-change events")
    return 0


def _http_client(cfg: MonitoringConfig) -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": cfg.rss.user_agent}, timeout=20.0, follow_redirects=True
    )


def yc_refresh(store: Store, cfg: MonitoringConfig, client: httpx.Client, web=None) -> str:
    """The weekly YC refresh: the company list, then feed discovery, then the homepage watches
    (when changedetection is configured). Discovery comes first so a company with a feed gets no
    watch."""
    companies = refresh_companies(store, cfg, client)
    with_feed = discover_all(store, cfg, client, utcnow())
    out = f"{companies} companies, {with_feed} with a feed"
    if web is not None:
        r = sync_yc_watches(web, store, cfg)
        out += (
            f"; watches {len(r.created)} created, {len(r.updated)} updated, {len(r.paused)} paused"
        )
    return out


def yc_refresh_first_run(store: Store, cfg: MonitoringConfig, now: datetime) -> datetime:
    """Now when the store holds no YC company or no refresh has succeeded; otherwise one
    `yc.refresh_interval` after the last success, so a restart does not refetch every site."""
    ok_at = store.get_cursor("job:yc.refresh:ok_at")
    if not store.yc_companies() or ok_at is None:
        return now
    return max(now, datetime.fromisoformat(ok_at) + cfg.yc.refresh_interval)


def cmd_yc_refresh(s, cfg, _args) -> int:
    web = _web_client(s) if s.changedetection_enabled else None
    with Store(s.ainews_db_path) as store, _http_client(cfg) as client:
        print(yc_refresh(store, cfg, client, web))
    return 0


def yc_watched(web: ChangeDetectionClient, cfg: MonitoringConfig) -> int:
    """The homepage watches changedetection actually holds and checks: the YC managed tag, not
    paused."""
    tag = next((u for u, t in web.list_tags().items() if t["title"] == cfg.yc.managed_tag), None)
    ours = [u for u, w in web.list_watches().items() if tag in (w.get("tags") or [])]
    return sum(1 for u in ours if not web.get_watch(u).get("paused"))  # the list omits `paused`


def cmd_yc_status(s, cfg, _args) -> int:
    with Store(s.ainews_db_path) as store:
        companies = [c for c in store.yc_companies() if in_batches(cfg, c)]
    with_feed = sum(1 for c in companies if c.get("feed_url"))
    watched = "watches unknown (changedetection is not configured)"
    if getattr(s, "changedetection_enabled", False):
        watched = f"{yc_watched(_web_client(s), cfg)} watched"
    print(f"YC: {'enabled' if cfg.yc.enabled else 'disabled'}, batches {', '.join(cfg.yc.batches)}")
    print(f"{len(companies)} companies, {with_feed} with a feed, {watched}")
    return 0


def cmd_x_queries(_s, cfg, _args) -> int:
    for q in build_queries(cfg):
        print(f"[{q.name}] ({len(q.query)}/{cfg.x.max_query_length} chars)\n  {q.query}")
    return 0


def cmd_x_collect(s, cfg, _args) -> int:
    with Store(s.ainews_db_path) as store:
        print(f"{collect_x(_x_client(s), store, cfg)} new viral-post events")
        billed = store.x_posts_billed_this_month()
        cost = billed * X_COST_PER_POST_USD
        print(f"billable posts this month (local estimate): {billed}, ~${cost:.2f}")
    return 0


def cmd_rss_collect(s, cfg, args) -> int:
    with Store(s.ainews_db_path) as store:
        res = RssCollector(store, cfg).collect(now=utcnow(), force=args.force, feeds=args.feed)
        print(f"{res.new} new, {res.seen} seen, {res.not_modified} not modified")
        for feed_id, message in res.errors.items():
            print(f"error: {feed_id}: {message}")
    return 1 if res.errors else 0


def cmd_papers_collect(s, cfg, args) -> int:
    end = args.date or datetime.now(PAPERS_TZ).date()
    failed = False
    with Store(s.ainews_db_path) as store, _http_client(cfg) as client:
        for back in range(args.days - 1, -1, -1):
            day = end - timedelta(days=back)
            try:
                new, listed = collect_papers(store, cfg, client, day)
            except Exception as exc:
                first = str(exc).splitlines()[0] if str(exc) else ""
                print(f"{day.isoformat()}: error: {type(exc).__name__}: {first}")
                failed = True
                continue
            print(f"{day.isoformat()}: {new} new, {listed} listed")
    return 1 if failed else 0


def cmd_papers_explain(s, cfg, args) -> int:
    """Explain the shown papers of each day, oldest first; `--dry-run` only counts them."""
    if not args.dry_run and not s.deepseek_enabled:
        sys.exit("DEEPSEEK_API_KEY is not set")
    end = args.date or datetime.now(PAPERS_TZ).date()
    ask = None if args.dry_run else deepseek_ask(s, cfg)
    failed = False
    with Store(s.ainews_db_path) as store:
        for back in range(args.days - 1, -1, -1):
            day = end - timedelta(days=back)
            papers = shown_papers(store, cfg, day)
            already = len(store.paper_notes([p.id for p in papers]))
            if ask is None:
                print(f"{day.isoformat()}: {len(papers) - already} need an explanation, "
                      f"{already} already")
                continue
            try:
                n = explain_papers(store, cfg, ask, papers)
            except Exception as exc:
                first = str(exc).splitlines()[0] if str(exc) else ""
                print(f"{day.isoformat()}: error: {type(exc).__name__}: {first}")
                failed = True
                continue
            print(f"{day.isoformat()}: {n} explained, {already} already")
    return 1 if failed else 0


EXPLAIN_RETRY_DAYS = 7  # how far back a run looks for shown papers still without an explanation


def explain_day(store: Store, cfg: MonitoringConfig, ask, day: date) -> str:
    """Explain the shown papers of `day` and of the `EXPLAIN_RETRY_DAYS - 1` days before it,
    after a collection, for the `papers.collect` job, one request per day that still has a paper
    without an explanation (a fully explained day costs nothing), so a failure is retried however
    long it lasted, within the week. A failure is logged and left as the `papers.explain` job's
    cursors, so `ainews status` and the push show it, and does not fail the collection; the next
    run tries again."""
    now = utcnow().isoformat()
    explained, failure = 0, None
    for back in range(EXPLAIN_RETRY_DAYS - 1, -1, -1):
        d = day - timedelta(days=back)
        try:
            explained += explain_papers(store, cfg, ask, shown_papers(store, cfg, d))
        except Exception as exc:
            error = (str(exc).splitlines() or [""])[0][:200]
            log.warning("papers.explain %s failed: %s: %s", d, type(exc).__name__, error)
            failure = f"{type(exc).__name__}: {error}"
    if failure:
        store.set_cursor("job:papers.explain:failed_at", now)
        store.set_cursor("job:papers.explain:error", failure)
        return f"{explained} explained, explaining failed"
    store.set_cursor("job:papers.explain:ok_at", now)
    return f"{explained} explained"


def cmd_digest_build(s, cfg, args) -> int:
    day = args.date or datetime.now(ZoneInfo(cfg.digest.timezone)).date()
    with Store(s.ainews_db_path) as store:
        d = build_digest(store, cfg, day)
    count = sum(len(sec.items) for sec in d.sections)
    print(f"digest {d.date.isoformat()}: {count} items, {d.dropped} dropped")
    return 0


def cmd_digest_show(s, cfg, args) -> int:
    with Store(s.ainews_db_path) as store:
        d = load_digest(store, args.date)
    if d is None:
        print(f"no digest stored{' for ' + args.date.isoformat() if args.date else ''}")
        return 1
    print(render_text(d, cfg))
    return 0


def cmd_digest_notify(s, _cfg, args) -> int:
    if args.test:
        with httpx.Client() as client:
            sent = notify_test(s, client)
        print("test push " + ("accepted" if sent else "not accepted (see the log)"))
        return 0 if sent else 1
    with Store(s.ainews_db_path) as store, httpx.Client() as client:
        d = load_digest(store, args.date)
        if d is None:
            print(f"no digest stored{' for ' + args.date.isoformat() if args.date else ''}")
            return 1
        sent = notify_digest(d, s, client, store, force=args.force)
    print(f"digest {d.date.isoformat()}: {'pushed' if sent else 'not pushed (see the log)'}")
    return 0 if sent else 1


def cmd_brief_build(s, cfg, args) -> int:
    day = args.date or datetime.now(ZoneInfo(cfg.brief.timezone)).date()
    with Store(s.ainews_db_path) as store:
        if args.dry_run:
            cands = brief_candidates(store, cfg, day)
            kinds = Counter(c["kind"] for c in cands)
            each = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) or "none"
            print(f"brief {day.isoformat()}: {len(cands)} candidates ({each})")
            print(f"user message: {len(user_message(cands))} characters; nothing sent")
            return 0
        if not s.deepseek_enabled:
            sys.exit("DEEPSEEK_API_KEY is not set; `ainews brief build --dry-run` needs none")
        payload = build_brief(store, cfg, day, brief_ask(s, cfg), cfg.brief.model)
    count = sum(len(v) for v in payload.values())
    print(f"brief {day.isoformat()}: {count} entries, {len(payload['top'])} top")
    return 0


def cmd_brief_show(s, _cfg, args) -> int:
    with Store(s.ainews_db_path) as store:
        row = store.get_brief(args.date.isoformat() if args.date else None)
        if row is None:
            print(f"no brief stored{' for ' + args.date.isoformat() if args.date else ''}")
            return 1
        p = row["payload"] or {}
        ids = [i for section in p.values() for entry in section for i in entry["item_ids"]]
        events = store.get_many(list(dict.fromkeys(ids)))
    print(render_brief(row, events))
    return 0


def cmd_events(s, _cfg, args) -> int:
    with Store(s.ainews_db_path) as store:
        for e in store.recent(limit=args.limit, source=args.source):
            if args.json:
                print(e.model_dump_json())
            else:
                metrics = " ".join(f"{k}={v}" for k, v in e.metrics.items() if v)
                print(f"{e.observed_at:%Y-%m-%d %H:%M} {e.source:<3} {e.title}  {e.url} {metrics}")
    return 0


def cmd_serve(s: Settings, cfg: MonitoringConfig, args) -> int:
    import uvicorn

    from ainews.reader.app import create_app

    app = create_app(db_path=s.ainews_db_path, config=cfg, settings=s)
    log.info("reader on http://%s:%d, store %s (read-only)", args.host, args.port, s.ainews_db_path)
    uvicorn.run(app, host=args.host, port=args.port, log_level=s.ainews_log_level.lower())
    return 0


def cmd_run(s: Settings, cfg: MonitoringConfig, _args) -> int:
    store = Store(s.ainews_db_path)
    jobs: list[Job] = []

    if cfg.web.enabled and s.changedetection_enabled:
        web = _web_client(s)

        def web_job():
            return f"{collect_web(web, store, cfg)} new"

        report = sync_watches(web, cfg)
        log.info(
            "watch sync: %d created, %d updated, %d paused",
            len(report.created),
            len(report.updated),
            len(report.paused),
        )
        jobs.append(Job("web.collect", Every(cfg.web.poll_interval), web_job))
    elif cfg.web.enabled:
        log.warning("web monitoring enabled but CHANGEDETECTION_API_KEY is not set; skipping")

    if cfg.x.enabled and s.x_enabled:
        x = _x_client(s)

        def x_job():
            return f"{collect_x(x, store, cfg)} new"

        schedule = DailyAt(tuple(cfg.x.schedule.times), cfg.x.schedule.timezone)
        catch_up = missed_slot(schedule, last_run(store), utcnow())
        if catch_up:
            log.info(
                "x.collect missed its last scheduled slot while the worker was down; running now"
            )
        jobs.append(Job("x.collect", schedule, x_job, run_at_start=catch_up))
    elif cfg.x.enabled:
        log.warning("X monitoring enabled but X_BEARER_TOKEN is not set; skipping")

    if cfg.rss.enabled and cfg.rss.feeds:
        rss = RssCollector(store, cfg)

        def rss_job():
            res = rss.collect(now=utcnow())
            errors = f", {len(res.errors)} errors" if res.errors else ""
            return f"{res.new} new, {res.seen} seen, {res.not_modified} not modified{errors}"

        jobs.append(Job("rss.collect", Every(timedelta(minutes=1)), rss_job))

    if cfg.papers.enabled:
        papers_client = _http_client(cfg)
        explain_ask = deepseek_ask(s, cfg) if cfg.papers.explain and s.deepseek_enabled else None
        if cfg.papers.explain and explain_ask is None:
            log.warning("paper explanations enabled but DEEPSEEK_API_KEY is not set; skipping")

        def papers_job():
            day = datetime.now(PAPERS_TZ).date()
            new, listed = collect_papers(store, cfg, papers_client, day)
            done = f"{day.isoformat()}: {new} new, {listed} listed"
            if explain_ask is not None:
                done += f", {explain_day(store, cfg, explain_ask, day)}"
            return done

        jobs.append(Job("papers.collect", Every(cfg.papers.interval), papers_job))

    if cfg.yc.enabled:
        yc_client = _http_client(cfg)
        yc_web = _web_client(s) if s.changedetection_enabled else None

        def yc_refresh_job():
            return yc_refresh(store, cfg, yc_client, yc_web)

        def yc_feeds_job():
            return f"{collect_yc_feeds(store, cfg, yc_client, utcnow())} new"

        first = yc_refresh_first_run(store, cfg, utcnow())
        jobs.append(
            Job("yc.refresh", Every(cfg.yc.refresh_interval), yc_refresh_job, next_run=first)
        )
        jobs.append(Job("yc.feeds", YC_FEEDS_AT, yc_feeds_job))

    if cfg.digest.enabled:
        digest_schedule = DailyAt((cfg.digest.time,), cfg.digest.timezone)
        push_client = httpx.Client()

        def digest_job():
            now = utcnow()
            slot = digest_schedule.last_at_or_before(now)
            day = slot.astimezone(digest_schedule.tz).date()
            try:
                d = build_digest(store, cfg, day)
            except Exception as exc:
                notify_failure(day, f"{type(exc).__name__}: {exc}", s, push_client, store)
                raise  # the scheduler records the failure
            store.set_cursor(DIGEST_LAST_RUN, now.isoformat())
            # this build succeeded; the scheduler records that only after we return
            problems = [
                p
                for p in current_problems(store, cfg, s, now, day)
                if not p.startswith("digest.build failed")
            ]
            pushed = notify_digest(d, s, push_client, store, problems=problems)
            count = sum(len(x.items) for x in d.sections)
            return f"{d.date.isoformat()}: {count} items, {'pushed' if pushed else 'no push'}"

        value = store.get_cursor(DIGEST_LAST_RUN)
        catch_up = missed_slot(
            digest_schedule, datetime.fromisoformat(value) if value else None, utcnow()
        )
        if catch_up:
            log.info("digest.build missed its slot while the worker was down; running now")
        jobs.append(Job("digest.build", digest_schedule, digest_job, run_at_start=catch_up))

        def retry_job():
            pushed = push_pending(store, cfg, s, push_client, utcnow())
            return "pushed" if pushed else "nothing to push"

        jobs.append(Job("push.retry", Every(timedelta(minutes=15)), retry_job))

    if cfg.brief.enabled and s.deepseek_enabled:
        brief_schedule = DailyAt((cfg.brief.time,), cfg.brief.timezone)
        ask = brief_ask(s, cfg)

        def brief_job():
            now = utcnow()
            slot = brief_schedule.last_at_or_before(now)
            day = slot.astimezone(brief_schedule.tz).date()
            # a failure is stored as the day's row by build_brief and recorded by the scheduler
            payload = build_brief(store, cfg, day, ask, cfg.brief.model)
            store.set_cursor(BRIEF_LAST_RUN, now.isoformat())
            return f"{day.isoformat()}: {len(payload['top'])} top stories"

        value = store.get_cursor(BRIEF_LAST_RUN)
        catch_up = missed_slot(
            brief_schedule, datetime.fromisoformat(value) if value else None, utcnow()
        )
        if catch_up:
            log.info("brief.build missed its slot while the worker was down; running now")
        jobs.append(Job("brief.build", brief_schedule, brief_job, run_at_start=catch_up))
    elif cfg.brief.enabled:
        log.warning("brief enabled but DEEPSEEK_API_KEY is not set; skipping")

    if not jobs:
        log.warning(
            "nothing to run: no source has credentials. Idling so the container stays up;"
            " set keys in .env and restart."
        )
        jobs.append(Job("idle", Every(cfg.web.poll_interval), lambda: "no sources configured"))

    run_forever(jobs, store=store)
    store.close()
    return 0


def _positive(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {n}")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ainews", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="validate config and show what is configured").set_defaults(
        fn=cmd_check
    )
    sub.add_parser("status", help="say what is wrong now; exits 1 if anything is").set_defaults(
        fn=cmd_status
    )
    sub.add_parser("run", help="sync watches, then run each source on its schedule").set_defaults(
        fn=cmd_run
    )

    web = sub.add_parser("web", help="website monitoring (changedetection.io)").add_subparsers(
        dest="web_command", required=True
    )
    sync = web.add_parser("sync", help="create/update watches from config")
    sync.add_argument("--dry-run", action="store_true")
    sync.set_defaults(fn=cmd_web_sync)
    web.add_parser("collect", help="store new page changes as events").set_defaults(
        fn=cmd_web_collect
    )

    x = sub.add_parser("x", help="viral post monitoring (X API)").add_subparsers(
        dest="x_command", required=True
    )
    x.add_parser("queries", help="print the search queries config produces").set_defaults(
        fn=cmd_x_queries
    )
    x.add_parser("collect", help="run an X collection now (outside the schedule)").set_defaults(
        fn=cmd_x_collect
    )

    rss = sub.add_parser("rss", help="RSS and Atom feeds").add_subparsers(
        dest="rss_command", required=True
    )
    rc = rss.add_parser("collect", help="fetch the feeds that are due and store new articles")
    rc.add_argument("--force", action="store_true", help="fetch every selected feed now")
    rc.add_argument("--feed", action="extend", nargs="+", metavar="ID", help="only these feeds")
    rc.set_defaults(fn=cmd_rss_collect)

    pp = sub.add_parser("papers", help="Hugging Face Daily Papers").add_subparsers(
        dest="papers_command", required=True
    )
    pc = pp.add_parser("collect", help="fetch and store the papers listed on a day, or several")
    pc.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD, New York (default today)")
    pc.add_argument(
        "--days", type=_positive, default=1, help="the N days ending at --date, oldest first"
    )
    pc.set_defaults(fn=cmd_papers_collect)
    pe = pp.add_parser("explain", help="explain the shown papers of a day, or several (DeepSeek)")
    pe.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD, New York (default today)")
    pe.add_argument(
        "--days", type=_positive, default=1, help="the N days ending at --date, oldest first"
    )
    pe.add_argument(
        "--dry-run", action="store_true", help="count the papers that need one; call nothing"
    )
    pe.set_defaults(fn=cmd_papers_explain)

    dg = sub.add_parser("digest", help="the morning digest").add_subparsers(
        dest="digest_command", required=True
    )
    db = dg.add_parser("build", help="build and store a digest now (replaces that date's)")
    db.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD, local (default today)")
    db.set_defaults(fn=cmd_digest_build)
    ds = dg.add_parser("show", help="print a stored digest as plain text")
    ds.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD (default the latest)")
    ds.set_defaults(fn=cmd_digest_show)
    dn = dg.add_parser("notify", help="push a stored digest to ntfy now")
    dn.add_argument("--test", action="store_true", help="send a test push; exits 1 if refused")
    dn.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD (default the latest)")
    dn.add_argument("--force", action="store_true", help="push even if this date was pushed")
    dn.set_defaults(fn=cmd_digest_notify)

    br = sub.add_parser("brief", help="the morning brief, written by DeepSeek").add_subparsers(
        dest="brief_command", required=True
    )
    bb = br.add_parser("build", help="build and store a brief now (replaces that date's)")
    bb.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD, local (default today)")
    bb.add_argument(
        "--dry-run", action="store_true", help="count the candidates; call nothing, store nothing"
    )
    bb.set_defaults(fn=cmd_brief_build)
    bs = br.add_parser("show", help="print a stored brief as plain text")
    bs.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD (default the latest)")
    bs.set_defaults(fn=cmd_brief_show)

    yc = sub.add_parser("yc", help="the recent YC batches").add_subparsers(
        dest="yc_command", required=True
    )
    yc.add_parser("refresh", help="fetch the company list and look for feeds now").set_defaults(
        fn=cmd_yc_refresh
    )
    yc.add_parser(
        "status", help="companies, companies with a feed, companies watched"
    ).set_defaults(fn=cmd_yc_status)

    sv = sub.add_parser("serve", help="serve the reading pages (Today, Latest, Archive)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8080)
    sv.set_defaults(fn=cmd_serve)

    ev = sub.add_parser("events", help="list recent events")
    ev.add_argument("--source", choices=["web", "x", "rss"])
    ev.add_argument("--limit", type=int, default=20)
    ev.add_argument("--json", action="store_true", help="one Event JSON object per line")
    ev.set_defaults(fn=cmd_events)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()
    logging.basicConfig(
        level=settings.ainews_log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config(settings.ainews_config)
    return args.fn(settings, config, args)

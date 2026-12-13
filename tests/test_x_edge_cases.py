"""Edge cases of the X collector: budget, pagination, errors, cross-query dedup."""

import itertools

import httpx
import pytest

from ainews.config import MonitoringConfig
from ainews.sources.x.client import XClient
from ainews.sources.x.collector import MAX_PAGES_PER_QUERY, collect_x


def endless_x(next_token=True, empty=False, ids=None):
    """Fake X that returns exactly max_results fresh posts per request, forever paginating."""
    counter = ids or itertools.count(1)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        n = int(request.url.params["max_results"])
        calls.append(request.url.params)
        assert 10 <= n <= 100
        posts = (
            []
            if empty
            else [
                {
                    "id": str(next(counter)),
                    "text": "Claude",
                    "author_id": "u",
                    "created_at": "2026-10-16T00:00:00Z",
                    "public_metrics": {"like_count": 9999},
                }
                for _ in range(n)
            ]
        )
        meta = {"result_count": len(posts), **({"next_token": "more"} if next_token else {})}
        return httpx.Response(200, json={"data": posts, "meta": meta})

    return handler, calls


def one_query(cfg: MonitoringConfig) -> MonitoringConfig:
    cfg.x.topics = []
    return cfg


@pytest.mark.parametrize("budget", [0, 9, 10, 15, 37, 250])
def test_budget_is_never_exceeded(small_config, store, budget):
    cfg = one_query(small_config)
    cfg.x.monthly_post_budget = budget
    cfg.x.max_posts_per_query = 1000
    handler, _ = endless_x()
    collect_x(XClient("https://x", "t", transport=httpx.MockTransport(handler)), store, cfg)
    assert store.x_posts_billed_this_month() <= budget
    # and it uses the budget rather than stopping early (within one minimum page)
    assert store.x_posts_billed_this_month() > budget - 10


def test_budget_carries_across_runs(small_config, store):
    cfg = one_query(small_config)
    cfg.x.monthly_post_budget = 120
    handler, _ = endless_x()
    client = XClient("https://x", "t", transport=httpx.MockTransport(handler))
    collect_x(client, store, cfg)
    collect_x(client, store, cfg)
    assert store.x_posts_billed_this_month() <= 120


def test_per_query_cap(small_config, store):
    cfg = one_query(small_config)
    cfg.x.max_posts_per_query = 30
    handler, calls = endless_x()
    collect_x(XClient("https://x", "t", transport=httpx.MockTransport(handler)), store, cfg)
    assert store.x_posts_billed_this_month() == 30
    assert [c["max_results"] for c in calls] == ["30"]


def test_page_cap_stops_runaway_pagination(small_config, store):
    cfg = one_query(small_config)
    cfg.x.max_posts_per_query = 1000
    handler, calls = endless_x()

    # force small pages: X may return fewer posts than asked for
    def small_pages(request):
        resp = handler(request)
        body = resp.json()
        body["data"] = body["data"][:5]
        return httpx.Response(200, json=body)

    collect_x(XClient("https://x", "t", transport=httpx.MockTransport(small_pages)), store, cfg)
    assert len(calls) == MAX_PAGES_PER_QUERY


def test_empty_page_with_next_token_does_not_loop(small_config, store):
    handler, calls = endless_x(empty=True)
    cfg = one_query(small_config)
    collect_x(XClient("https://x", "t", transport=httpx.MockTransport(handler)), store, cfg)
    assert len(calls) == 1


def test_bad_query_is_skipped_and_others_run(small_config, store):
    seen = []

    def handler(request):
        seen.append(request.url.params["query"])
        if len(seen) == 1:
            return httpx.Response(400, json={"title": "Invalid Request"})
        return httpx.Response(200, json={"meta": {"result_count": 0}})

    collect_x(
        XClient("https://x", "t", transport=httpx.MockTransport(handler)), store, small_config
    )
    assert len(seen) == 2  # company query failed, topic query still ran


@pytest.mark.parametrize("status", [401, 402, 403, 500, 503])
def test_auth_billing_and_server_errors_stop_the_run(small_config, store, status):
    seen = []

    def handler(request):
        seen.append(1)
        return httpx.Response(status, json={"title": "nope"})

    assert (
        collect_x(
            XClient("https://x", "t", transport=httpx.MockTransport(handler)), store, small_config
        )
        == 0
    )
    assert len(seen) == 1


def test_network_error_stops_the_run(small_config, store):
    def handler(request):
        raise httpx.ConnectError("down")

    assert (
        collect_x(
            XClient("https://x", "t", transport=httpx.MockTransport(handler)), store, small_config
        )
        == 0
    )


def test_post_found_by_two_queries_is_one_event_with_both_tags(small_config, store):
    post = {
        "id": "42",
        "text": "an AI agent from Claude",
        "author_id": "u",
        "created_at": "2026-10-16T00:00:00Z",
        "public_metrics": {"like_count": 5000},
    }

    def handler(request):
        return httpx.Response(200, json={"data": [post], "meta": {"result_count": 1}})

    client = XClient("https://x", "t", transport=httpx.MockTransport(handler))
    assert collect_x(client, store, small_config) == 1
    assert store.x_posts_billed_this_month() == 1  # same post, same day: billed once
    [event] = store.recent(source="x")
    assert event.tags == ["agents", "anthropic"]
    assert event.companies == ["anthropic"]


def test_collect_records_last_run_even_when_x_fails(small_config, store):
    from ainews.sources.x.collector import last_run

    client = XClient("https://x", "t", transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    assert last_run(store) is None
    collect_x(client, store, small_config)
    assert last_run(store) is not None


def test_old_billing_rows_are_pruned(store):
    store.record_x_usage(["1"])
    store.conn.execute("UPDATE x_reads SET day = '2000-01-01'")
    store.prune_x_reads(older_than_days=40)
    assert store.conn.execute("SELECT COUNT(*) FROM x_reads").fetchone()[0] == 0

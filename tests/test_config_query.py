from datetime import timedelta

import pytest
from pydantic import ValidationError

from ainews.config import MonitoringConfig, Thresholds, parse_duration
from ainews.sources.x.query import QueryTooLong, build_queries, engagement_clause, pack_terms


def test_parse_duration():
    assert parse_duration("30m") == timedelta(minutes=30)
    assert parse_duration("1d") == timedelta(days=1)
    assert parse_duration(90) == timedelta(seconds=90)
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_shipped_config_is_valid_and_queries_fit(shipped_config):
    queries = build_queries(shipped_config)
    assert queries
    for q in queries:
        assert len(q.query) <= shipped_config.x.max_query_length
        assert "min_faves" not in q.query and "min_retweets" not in q.query


def test_engagement_clause():
    assert engagement_clause(Thresholds(min_likes=10)) == "min_likes:10"
    assert (
        engagement_clause(Thresholds(min_likes=10, min_reposts=5, match="any"))
        == "(min_likes:10 OR min_reposts:5)"
    )
    assert (
        engagement_clause(Thresholds(min_likes=10, min_reposts=5, match="all"))
        == "min_likes:10 min_reposts:5"
    )


def test_thresholds_passes():
    any_ = Thresholds(min_likes=100, min_reposts=50, match="any")
    all_ = Thresholds(min_likes=100, min_reposts=50, match="all")
    m = {"like_count": 150, "retweet_count": 10}
    assert any_.passes(m) and not all_.passes(m)


def test_thresholds_require_a_floor():
    with pytest.raises(ValidationError):
        Thresholds()


def test_company_query_shape(small_config):
    q = next(q for q in build_queries(small_config) if q.name == "anthropic")
    assert q.query == (
        "(Claude OR Anthropic OR from:AnthropicAI) (min_likes:500 OR min_reposts:100) "
        "-is:retweet lang:en"
    )
    assert q.companies == ["anthropic"]


def test_multiword_terms_are_quoted(small_config):
    q = next(q for q in build_queries(small_config) if q.name == "agents")
    assert '"AI agent"' in q.query


def test_long_term_lists_are_split():
    t = Thresholds(min_likes=1000)
    terms = [f"keyword{i:03d}" for i in range(120)]
    queries = pack_terms(terms, t, "-is:retweet lang:en", 512)
    assert len(queries) > 1
    assert all(len(q) <= 512 for q in queries)
    joined = " ".join(queries)
    assert all(term in joined for term in terms)


def test_single_oversized_term_rejected():
    with pytest.raises(QueryTooLong):
        pack_terms(["x" * 600], Thresholds(min_likes=1), "", 512)


def test_duplicate_page_urls_rejected(small_config):
    data = small_config.model_dump(mode="json")
    data["companies"].append({**data["companies"][0], "id": "other"})
    with pytest.raises(ValidationError):
        MonitoringConfig.model_validate(data)


def test_lookback_limited_to_recent_window(small_config):
    data = small_config.model_dump(mode="json")
    data["x"]["lookback"] = "7d"
    with pytest.raises(ValidationError):
        MonitoringConfig.model_validate(data)

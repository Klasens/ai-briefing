"""Build X recent-search queries from config.

Every query has the shape

    (<term> OR <term> ...) <engagement floors> <base filters>

The engagement floors are the API operators `min_likes:`, `min_reposts:`, `min_replies:`. They
are not the web-search names `min_faves:` / `min_retweets:`; X rejects those with a 400.
Putting the floors in the query matters for cost: X bills per post returned, so filtering on
X's side means we only pay for posts that already cleared the bar.

Queries are capped at 512 characters on self-serve access. A term list that does not fit is split
into several queries, each under the cap.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ainews.config import MonitoringConfig, Thresholds


class QueryTooLong(ValueError):
    pass


@dataclass(frozen=True)
class SearchQuery:
    name: str  # topic name or company id; becomes an event tag
    query: str
    thresholds: Thresholds
    companies: list[str] = field(default_factory=list)


def format_term(term: str) -> str:
    term = term.strip()
    if " " in term and not (term.startswith('"') or term.startswith("(")):
        return f'"{term}"'
    return term


def engagement_clause(t: Thresholds) -> str:
    ops = t.operators()
    if len(ops) == 1 or t.match == "all":
        return " ".join(ops)
    return "(" + " OR ".join(ops) + ")"


def _assemble(group: str, thresholds: Thresholds, base_filters: str) -> str:
    return " ".join(part for part in (group, engagement_clause(thresholds), base_filters) if part)


def pack_terms(
    terms: list[str], thresholds: Thresholds, base_filters: str, max_len: int
) -> list[str]:
    """Greedily pack OR-ed terms into as few queries as fit under max_len."""
    queries: list[str] = []
    current: list[str] = []

    def render(ts: list[str]) -> str:
        group = ts[0] if len(ts) == 1 else "(" + " OR ".join(ts) + ")"
        return _assemble(group, thresholds, base_filters)

    for term in map(format_term, terms):
        if len(render([term])) > max_len:
            raise QueryTooLong(f"term {term!r} alone makes a query over {max_len} characters")
        if current and len(render([*current, term])) > max_len:
            queries.append(render(current))
            current = []
        current.append(term)
    if current:
        queries.append(render(current))
    return queries


def build_queries(config: MonitoringConfig) -> list[SearchQuery]:
    x = config.x
    out: list[SearchQuery] = []

    if x.company_queries:
        for company in config.companies:
            terms = [*company.keywords, *(f"from:{h}" for h in company.x_handles)]
            if not terms:
                continue
            parts = pack_terms(terms, x.thresholds, x.base_filters, x.max_query_length)
            for i, q in enumerate(parts):
                name = company.id if len(parts) == 1 else f"{company.id}-{i + 1}"
                out.append(SearchQuery(name, q, x.thresholds, [company.id]))

    for topic in x.topics:
        thresholds = topic.thresholds or x.thresholds
        if topic.query:
            q = _assemble(f"({topic.query})", thresholds, x.base_filters)
            if len(q) > x.max_query_length:
                raise QueryTooLong(f"topic {topic.name}: {len(q)} > {x.max_query_length} chars")
            out.append(SearchQuery(topic.name, q, thresholds))
            continue
        parts = pack_terms(topic.terms, thresholds, x.base_filters, x.max_query_length)
        for i, q in enumerate(parts):
            name = topic.name if len(parts) == 1 else f"{topic.name}-{i + 1}"
            out.append(SearchQuery(name, q, thresholds))

    return out

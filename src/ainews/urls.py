"""Canonical links: one spelling for one page, so the same story reached through different feeds
(or with tracking parameters) is recognised as the same item."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

# Tracking parameters that never change which page is served.
_DROP_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref"}
_DEFAULT_PORTS = {"http": ":80", "https": ":443"}


def _keep(pair: str) -> bool:
    key = pair.split("=", 1)[0].lower()
    return bool(pair) and not key.startswith("utm_") and key not in _DROP_PARAMS


def canonical_url(url: str) -> str:
    """Normalize an absolute http(s) URL; anything else comes back stripped, otherwise unchanged.

    Query pairs are kept as written (no re-encoding) and sorted by key; `sorted` is stable, so
    repeated keys keep their order.
    """
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return url
    # Credentials keep their case; only the host is case-insensitive.
    userinfo, _, host = parts.netloc.rpartition("@")
    host = host.lower()
    if host.endswith(_DEFAULT_PORTS[scheme]):
        host = host.rsplit(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    if userinfo:
        host = f"{userinfo}@{host}"
    path = parts.path.rstrip("/") or "/"
    pairs = [p for p in parts.query.split("&") if _keep(p)]
    query = "&".join(sorted(pairs, key=lambda p: p.split("=", 1)[0]))
    return urlunsplit(("https", host, path, query, ""))

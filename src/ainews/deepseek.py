"""DeepSeek's chat completions API, asked for one JSON object. The repo's one metered provider:
the morning brief and the papers' plain-English explanations.
"""

from __future__ import annotations

import json
from collections.abc import Collection

import httpx

URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-flash"  # DeepSeek V4.1 Flash
SHORT_ID = 8  # the shortest start of an id taken for the whole id


def chat_json(
    key: str,
    system: str,
    user: str,
    *,
    url: str = URL,
    model: str = MODEL,
    max_tokens: int,
    timeout: float,
    effort: str | None = None,
    client: httpx.Client | None = None,
) -> dict:
    """The JSON object DeepSeek answers `system` and `user` with. A given `client` is used (for
    tests); otherwise the call opens its own. Raises `RuntimeError` when the request fails and
    `ValueError` when the answer is cut off, declined or not a JSON object. The key goes only into
    the Authorization header, never into a log or an error message."""
    if not key:
        raise ValueError("DEEPSEEK_API_KEY is not set")
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": max_tokens,
    }
    if effort:
        body["reasoning_effort"] = effort
    headers = {"Authorization": f"Bearer {key}"}
    try:
        if client is not None:
            resp = client.post(url, json=body, headers=headers, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as own:
                resp = own.post(url, json=body, headers=headers)
    except httpx.HTTPError as e:
        message = f"DeepSeek request failed: {type(e).__name__}: {e}"
        raise RuntimeError(_redact(message, key)) from None
    if resp.status_code != 200:
        message = f"DeepSeek returned {resp.status_code}: {resp.text[:300]}"
        raise RuntimeError(_redact(message, key))
    try:
        choice = resp.json()["choices"][0]
        reason = choice.get("finish_reason")
        if reason in ("length", "content_filter"):
            raise ValueError(f"the answer stopped early (finish_reason {reason})")
        data = json.loads(choice["message"]["content"])
        if not isinstance(data, dict):
            raise TypeError(f"the answer is a {type(data).__name__}, not an object")
        return data
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        raise ValueError(f"DeepSeek's answer did not parse: {type(e).__name__}: {e}") from None


def match_id(cited: str, given: Collection[str]) -> str | None:
    """The given id a cited one names: itself, or the one id it is the start of when it is at
    least `SHORT_ID` characters long (the model sometimes cites the first eight characters of an
    id; 2026-12-03). An id that matches none, or starts more than one, names nothing."""
    if cited in given:
        return cited
    if len(cited) < SHORT_ID:
        return None
    found = [g for g in given if g.startswith(cited)]
    return found[0] if len(found) == 1 else None


def _redact(message: str, key: str) -> str:
    return message.replace(key, "***") if key else message

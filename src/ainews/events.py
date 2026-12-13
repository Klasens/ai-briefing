"""The shared event format.

Every source (website changes, X posts, future ones) emits `Event`s. Downstream stages
(classification, digests, notifications) read events from the store and never talk to a source
directly, so adding a source means writing one collector that produces this shape.

Identity: an event is identified by `(source, source_id)`. `source_id` is the source's own natural
key (an X post id, a changedetection watch uuid plus snapshot timestamp). `id` is a UUIDv5 derived
from that pair, so the same real-world item always gets the same id, no matter which process or
run observed it. That is what makes deduplication work across restarts.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from ainews.urls import canonical_url

# Stays 1: `canonical_url` was added with a default (derived from `url`), so every version-1
# event still reads and writes the same. Bump only for a change old readers cannot absorb.
SCHEMA_VERSION = 1

# Fixed namespace so event ids are stable forever. Never change this value.
EVENT_NAMESPACE = uuid.UUID("6f1c2a52-0d43-4d7e-9a5e-3b8f0c1e7a21")


class Source(StrEnum):
    WEB = "web"
    X = "x"
    RSS = "rss"
    PAPERS = "papers"


class EventKind(StrEnum):
    PAGE_CHANGED = "page_changed"
    VIRAL_POST = "viral_post"
    ARTICLE = "article"
    PAPER = "paper"


def event_id(source: Source | str, source_id: str) -> str:
    return str(uuid.uuid5(EVENT_NAMESPACE, f"{Source(source).value}:{source_id}"))


def utcnow() -> datetime:
    return datetime.now(UTC)


class Event(BaseModel):
    schema_version: Literal[1] = SCHEMA_VERSION
    id: str = ""
    source: Source
    kind: EventKind
    source_id: str = Field(description="The source's natural key for this item.")

    url: str
    canonical_url: str = Field("", description="Normalized `url`; derived when left empty.")
    title: str
    text: str = Field("", description="Body: the diff excerpt for a page, the post text for X.")
    author: str | None = None

    occurred_at: datetime = Field(description="When it happened at the source.")
    observed_at: datetime = Field(default_factory=utcnow, description="When we saw it.")

    companies: list[str] = Field(default_factory=list, description="Company ids from config.")
    categories: list[str] = Field(
        default_factory=list, description="e.g. announcements, pricing, docs, policy, product."
    )
    tags: list[str] = Field(default_factory=list, description="Free-form: query names, etc.")
    metrics: dict[str, int] = Field(default_factory=dict, description="Engagement counts, if any.")
    raw: dict[str, Any] = Field(default_factory=dict, description="Source payload, for replay.")

    @model_validator(mode="after")
    def _derive_id(self) -> Event:
        expected = event_id(self.source, self.source_id)
        if not self.id:
            self.id = expected
        elif self.id != expected:
            raise ValueError(f"event id {self.id} does not match {self.source}:{self.source_id}")
        if not self.canonical_url:
            self.canonical_url = canonical_url(self.url)
        return self

    @property
    def dedup_key(self) -> str:
        return f"{self.source.value}:{self.source_id}"

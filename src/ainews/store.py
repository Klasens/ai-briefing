"""SQLite event store: persistence, deduplication, collector cursors and X usage accounting.

SQLite is enough for one person's event volume (thousands a day at most) and keeps the stack to a
single file on a volume. Everything goes through this class, so moving to Postgres later is a
change in one place.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ainews.events import Event, utcnow
from ainews.urls import canonical_url


def _add_canonical_url(c: sqlite3.Connection) -> None:
    """Migration 2: a `canonical_url` column, indexed, backfilled in Python (SQL can't call
    `canonical_url`)."""
    c.execute("ALTER TABLE events ADD COLUMN canonical_url TEXT NOT NULL DEFAULT ''")
    c.execute("CREATE INDEX events_canonical ON events (canonical_url)")
    rows = c.execute("SELECT id, url FROM events").fetchall()
    c.executemany(
        "UPDATE events SET canonical_url = ? WHERE id = ?",
        [(canonical_url(url), id_) for id_, url in rows],
    )


# Append only. Each entry runs once, in order, tracked by PRAGMA user_version. An entry is SQL
# (statements separated by `;`) or a Python step for what SQL can't do.
MIGRATIONS: list[str | Callable[[sqlite3.Connection], None]] = [
    """
    CREATE TABLE events (
        id             TEXT PRIMARY KEY,
        dedup_key      TEXT NOT NULL UNIQUE,
        schema_version INTEGER NOT NULL,
        source         TEXT NOT NULL,
        kind           TEXT NOT NULL,
        source_id      TEXT NOT NULL,
        url            TEXT NOT NULL,
        title          TEXT NOT NULL,
        text           TEXT NOT NULL,
        author         TEXT,
        occurred_at    TEXT NOT NULL,
        first_seen_at  TEXT NOT NULL,
        last_seen_at   TEXT NOT NULL,
        seen_count     INTEGER NOT NULL DEFAULT 1,
        companies      TEXT NOT NULL,
        categories     TEXT NOT NULL,
        tags           TEXT NOT NULL,
        metrics        TEXT NOT NULL,
        raw            TEXT NOT NULL
    );
    CREATE INDEX events_occurred ON events (occurred_at);
    CREATE INDEX events_source_kind ON events (source, kind);

    CREATE TABLE cursors (
        name       TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE x_usage (
        day            TEXT PRIMARY KEY,   -- UTC date, YYYY-MM-DD
        requests       INTEGER NOT NULL DEFAULT 0,
        posts_returned INTEGER NOT NULL DEFAULT 0,
        posts_billable INTEGER NOT NULL DEFAULT 0   -- unique posts that day, as X bills
    );

    CREATE TABLE x_reads (
        day     TEXT NOT NULL,
        post_id TEXT NOT NULL,
        PRIMARY KEY (day, post_id)
    );
    """,
    _add_canonical_url,
    """
    CREATE TABLE digests (
        date         TEXT PRIMARY KEY,   -- local date of the digest, YYYY-MM-DD
        generated_at TEXT NOT NULL,
        window_start TEXT NOT NULL,
        window_end   TEXT NOT NULL,
        items        TEXT NOT NULL,      -- JSON: {section: [[lead id, also ids...], ...]}
        dropped      INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE yc_companies (
        slug            TEXT PRIMARY KEY,
        name            TEXT NOT NULL,
        batch           TEXT NOT NULL,   -- as the API writes it, e.g. "Fall 2026"
        website         TEXT NOT NULL,   -- '' when the company lists none
        one_liner       TEXT NOT NULL,
        feed_url        TEXT,            -- set by the feed sweep, NULL until looked for
        feed_checked_at TEXT,
        refreshed_at    TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE briefs (
        date         TEXT PRIMARY KEY,   -- local date of the brief, YYYY-MM-DD
        generated_at TEXT NOT NULL,
        model        TEXT NOT NULL,
        input_count  INTEGER NOT NULL,   -- items sent to the model
        payload      TEXT,               -- JSON of a BriefOut, NULL when the attempt failed
        error        TEXT                -- why it failed, NULL when it worked
    );
    """,
    """
    CREATE TABLE paper_notes (
        paper_id   TEXT PRIMARY KEY,     -- the paper's event id
        text       TEXT NOT NULL,        -- its plain-English explanation
        model      TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    """,
]


@dataclass(frozen=True)
class SaveResult:
    new: bool
    event_id: str


class Store:
    def __init__(self, path: Path | str, readonly: bool = False):
        """`readonly` opens an existing database for reading only (the reader's side): it never
        migrates or writes, and SQLite refuses any write on the connection."""
        self.path = Path(path)
        if readonly:
            self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None)
            self.conn.row_factory = sqlite3.Row
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            if version < len(MIGRATIONS):
                raise RuntimeError(
                    f"{self.path} is at schema {version}, this build expects {len(MIGRATIONS)};"
                    " run the worker once to migrate it"
                )
            return
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def migrate(self) -> None:
        current = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for version, step in enumerate(MIGRATIONS[current:], start=current + 1):
            with self.tx() as c:
                if callable(step):
                    step(c)
                else:
                    for statement in filter(str.strip, step.split(";")):
                        c.execute(statement)
                c.execute(f"PRAGMA user_version = {version}")

    # -- events -------------------------------------------------------------------------------

    def save(self, event: Event) -> SaveResult:
        """Insert a new event, or, if already seen, refresh its metrics and last-seen time.

        Content fields of a known event are never overwritten: the first observation is the
        record. Metrics change (an X post keeps gaining likes), so they track the latest.
        `companies` and `tags` are unioned, so a post found by two queries carries both.
        """
        now = utcnow().isoformat()
        with self.tx() as c:
            cur = c.execute(
                """
                INSERT OR IGNORE INTO events (
                    id, dedup_key, schema_version, source, kind, source_id, url, canonical_url,
                    title, text, author, occurred_at, first_seen_at, last_seen_at, companies,
                    categories, tags, metrics, raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.dedup_key,
                    event.schema_version,
                    event.source.value,
                    event.kind.value,
                    event.source_id,
                    event.url,
                    event.canonical_url,
                    event.title,
                    event.text,
                    event.author,
                    _utc(event.occurred_at),
                    _utc(event.observed_at),
                    _utc(event.observed_at),
                    json.dumps(event.companies),
                    json.dumps(event.categories),
                    json.dumps(event.tags),
                    json.dumps(event.metrics),
                    json.dumps(event.raw, default=str),
                ),
            )
            if cur.rowcount == 1:
                return SaveResult(new=True, event_id=event.id)
            # Seen again, possibly by a different query: union the labels, refresh metrics.
            row = c.execute(
                "SELECT companies, tags, metrics FROM events WHERE dedup_key = ?",
                (event.dedup_key,),
            ).fetchone()
            companies = sorted(set(json.loads(row["companies"])) | set(event.companies))
            tags = sorted(set(json.loads(row["tags"])) | set(event.tags))
            metrics = event.metrics or json.loads(row["metrics"])
            c.execute(
                """
                UPDATE events SET last_seen_at = ?, seen_count = seen_count + 1,
                    companies = ?, tags = ?, metrics = ?
                WHERE dedup_key = ?
                """,
                (
                    now,
                    json.dumps(companies),
                    json.dumps(tags),
                    json.dumps(metrics),
                    event.dedup_key,
                ),
            )
            return SaveResult(new=False, event_id=event.id)

    def get(self, event_id: str) -> Event | None:
        row = self.conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return _row_to_event(row) if row else None

    def recent(
        self, limit: int = 20, source: str | None = None, since: datetime | None = None
    ) -> list[Event]:
        sql, args = "SELECT * FROM events WHERE 1=1", []
        if source:
            sql += " AND source = ?"
            args.append(source)
        if since:
            sql += " AND first_seen_at >= ?"
            args.append(since.isoformat())
        sql += " ORDER BY first_seen_at DESC LIMIT ?"
        args.append(limit)
        return [_row_to_event(r) for r in self.conn.execute(sql, args)]

    def query(
        self,
        since: datetime | None = None,
        until: datetime | None = None,
        source: str | None = None,
        company: str | None = None,
        category: str | None = None,
        feed: str | None = None,
        limit: int = 50,
        offset: int = 0,
        exclude_source: str | None = None,
    ) -> list[Event]:
        """Events newest `occurred_at` first. `since` is inclusive, `until` exclusive. `company`
        and `category` match one entry of those lists; `feed` matches the tag `feed:<id>`;
        `exclude_source` leaves one source out."""
        sql, args = "SELECT * FROM events WHERE 1=1", []
        if since:
            sql += " AND occurred_at >= ?"
            args.append(_utc(since))
        if until:
            sql += " AND occurred_at < ?"
            args.append(_utc(until))
        if source:
            sql += " AND source = ?"
            args.append(source)
        if exclude_source:
            sql += " AND source != ?"
            args.append(exclude_source)
        for column, value in (
            ("companies", company),
            ("categories", category),
            ("tags", f"feed:{feed}" if feed else None),
        ):
            if value:
                sql += f" AND EXISTS (SELECT 1 FROM json_each({column}) WHERE value = ?)"
                args.append(value)
        sql += " ORDER BY occurred_at DESC, id LIMIT ? OFFSET ?"
        args += [limit, offset]
        return [_row_to_event(r) for r in self.conn.execute(sql, args)]

    def by_canonical(self, urls: list[str]) -> dict[str, list[Event]]:
        """Events for each canonical link, oldest `occurred_at` first. Every asked-for link is a
        key, empty when nothing matches."""
        found: dict[str, list[Event]] = {u: [] for u in urls}
        unique = list(found)
        for i in range(0, len(unique), 500):  # stay under SQLite's bound-parameter limit
            chunk = unique[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for row in self.conn.execute(
                f"SELECT * FROM events WHERE canonical_url IN ({marks}) ORDER BY occurred_at, id",
                chunk,
            ):
                found[row["canonical_url"]].append(_row_to_event(row))
        return found

    def seen_between(self, start: datetime, end: datetime) -> list[Event]:
        """Events first seen in [start, end), oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM events WHERE first_seen_at >= ? AND first_seen_at < ?"
            " ORDER BY first_seen_at, id",
            (_utc(start), _utc(end)),
        )
        return [_row_to_event(r) for r in rows]

    def get_many(self, ids: list[str]) -> dict[str, Event]:
        found: dict[str, Event] = {}
        for i in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for row in self.conn.execute(f"SELECT * FROM events WHERE id IN ({marks})", chunk):
                found[row["id"]] = _row_to_event(row)
        return found

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    # -- cursors ------------------------------------------------------------------------------

    def get_cursor(self, name: str) -> str | None:
        row = self.conn.execute("SELECT value FROM cursors WHERE name = ?", (name,)).fetchone()
        return row["value"] if row else None

    def set_cursor(self, name: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO cursors (name, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (name, value, utcnow().isoformat()),
        )

    def delete_cursor(self, name: str) -> None:
        self.conn.execute("DELETE FROM cursors WHERE name = ?", (name,))

    def cursors(self, prefix: str) -> dict[str, str]:
        """Every cursor whose name starts with `prefix`, by name."""
        rows = self.conn.execute(
            "SELECT name, value FROM cursors WHERE substr(name, 1, ?) = ? ORDER BY name",
            (len(prefix), prefix),
        )
        return {row["name"]: row["value"] for row in rows}

    # -- YC companies -------------------------------------------------------------------------

    def upsert_yc_companies(self, rows: list[dict]) -> int:
        """Insert or update companies by slug; returns how many slugs were new. Name, batch,
        website and one-liner follow the latest fetch; `feed_url` and `feed_checked_at` belong to
        the feed sweep and are left alone."""
        now = utcnow().isoformat()
        with self.tx() as c:
            known = {r[0] for r in c.execute("SELECT slug FROM yc_companies")}
            c.executemany(
                "INSERT INTO yc_companies (slug, name, batch, website, one_liner, refreshed_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (slug) DO UPDATE SET name = excluded.name, batch = excluded.batch,"
                " website = excluded.website, one_liner = excluded.one_liner,"
                " refreshed_at = excluded.refreshed_at",
                [
                    (r["slug"], r["name"], r["batch"], r["website"], r["one_liner"], now)
                    for r in rows
                ],
            )
        return len({r["slug"] for r in rows} - known)

    def yc_companies(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM yc_companies ORDER BY name COLLATE NOCASE, slug")
        return [dict(r) for r in rows]

    def set_yc_feed(self, slug: str, feed_url: str | None, checked_at: datetime) -> None:
        """Record the feed sweep's finding for a company: its feed, or None when it has none."""
        self.conn.execute(
            "UPDATE yc_companies SET feed_url = ?, feed_checked_at = ? WHERE slug = ?",
            (feed_url, _utc(checked_at), slug),
        )

    # -- digests ------------------------------------------------------------------------------

    def save_digest(
        self,
        date: str,
        generated_at: datetime,
        window_start: datetime,
        window_end: datetime,
        items: dict[str, list[list[str]]],
        dropped: int,
    ) -> None:
        """Store a digest, replacing any earlier build for the same date."""
        self.conn.execute(
            "INSERT OR REPLACE INTO digests"
            " (date, generated_at, window_start, window_end, items, dropped)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                date,
                _utc(generated_at),
                _utc(window_start),
                _utc(window_end),
                json.dumps(items),
                dropped,
            ),
        )

    def get_digest(self, date: str | None = None) -> dict | None:
        """The stored digest for `date`, or the latest one when `date` is None."""
        if date:
            row = self.conn.execute("SELECT * FROM digests WHERE date = ?", (date,)).fetchone()
        else:
            row = self.conn.execute("SELECT * FROM digests ORDER BY date DESC LIMIT 1").fetchone()
        return _digest_row(row) if row else None

    def list_digests(self) -> list[dict]:
        """Every stored digest, newest first, with its item count under `count`."""
        rows = self.conn.execute("SELECT * FROM digests ORDER BY date DESC")
        out = []
        for row in rows:
            d = _digest_row(row)
            d["count"] = sum(len(groups) for groups in d["items"].values())
            out.append(d)
        return out

    def edition_days(self) -> dict[str, dict]:
        """Every day with a digest or a brief row, by date: whether it has a digest, a brief row
        (failed or not) and a brief that was built. Dates only; nothing is parsed."""
        days: dict[str, dict] = {}
        for (d,) in self.conn.execute("SELECT date FROM digests"):
            days[d] = {"digest": True, "brief": False, "built": False}
        for d, built in self.conn.execute("SELECT date, payload IS NOT NULL FROM briefs"):
            day = days.setdefault(d, {"digest": False, "brief": False, "built": False})
            day["brief"], day["built"] = True, bool(built)
        return days

    def digest_before(self, date: str) -> dict | None:
        """The latest stored digest dated before `date`."""
        row = self.conn.execute(
            "SELECT * FROM digests WHERE date < ? ORDER BY date DESC LIMIT 1", (date,)
        ).fetchone()
        return _digest_row(row) if row else None

    # -- briefs -------------------------------------------------------------------------------

    def save_brief(
        self,
        day: str,
        payload: dict | None,
        model: str,
        input_count: int,
        error: str | None = None,
    ) -> None:
        """Store a brief, or a failed attempt with its error, replacing that day's row."""
        self.conn.execute(
            "INSERT OR REPLACE INTO briefs"
            " (date, generated_at, model, input_count, payload, error)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                day,
                _utc(utcnow()),
                model,
                input_count,
                None if payload is None else json.dumps(payload),
                error,
            ),
        )

    def get_brief(self, day: str | None = None) -> dict | None:
        """The row for `day`, failed or not; with no day, the newest brief that has a payload."""
        if day:
            row = self.conn.execute("SELECT * FROM briefs WHERE date = ?", (day,)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM briefs WHERE payload IS NOT NULL ORDER BY date DESC LIMIT 1"
            ).fetchone()
        return _brief_row(row) if row else None

    def list_briefs(self) -> list[dict]:
        """Every stored brief and failed attempt, newest first."""
        return [_brief_row(r) for r in self.conn.execute("SELECT * FROM briefs ORDER BY date DESC")]

    # -- paper notes ---------------------------------------------------------------------------

    def save_paper_notes(self, notes: dict[str, str], model: str) -> None:
        """Store plain-English explanations by paper id, replacing any earlier one."""
        now = _utc(utcnow())
        with self.tx() as c:
            c.executemany(
                "INSERT OR REPLACE INTO paper_notes (paper_id, text, model, created_at)"
                " VALUES (?, ?, ?, ?)",
                [(paper_id, text, model, now) for paper_id, text in notes.items()],
            )

    def paper_notes(self, ids: list[str]) -> dict[str, str]:
        """The stored explanations of these papers, by id; a paper without one is left out."""
        if not ids:
            return {}
        marks = ", ".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT paper_id, text FROM paper_notes WHERE paper_id IN ({marks})", list(ids)
        )
        return {r["paper_id"]: r["text"] for r in rows}

    # -- X usage ------------------------------------------------------------------------------

    def record_x_usage(self, post_ids: list[str]) -> int:
        """Meter one search request. X bills each post once per UTC day however many times it
        is returned, so only the first sighting of a post on a given day is billable. Returns
        the number of billable posts in this response."""
        day = utcnow().date().isoformat()
        with self.tx() as c:
            billable = 0
            for post_id in post_ids:
                cur = c.execute(
                    "INSERT OR IGNORE INTO x_reads (day, post_id) VALUES (?, ?)", (day, post_id)
                )
                billable += cur.rowcount
            c.execute(
                """
                INSERT INTO x_usage (day, requests, posts_returned, posts_billable)
                VALUES (?, 1, ?, ?)
                ON CONFLICT(day) DO UPDATE SET requests = requests + 1,
                    posts_returned = posts_returned + excluded.posts_returned,
                    posts_billable = posts_billable + excluded.posts_billable
                """,
                (day, len(post_ids), billable),
            )
        return billable

    def prune_x_reads(self, older_than_days: int) -> None:
        cutoff = (utcnow() - timedelta(days=older_than_days)).date().isoformat()
        self.conn.execute("DELETE FROM x_reads WHERE day < ?", (cutoff,))

    def x_posts_billed_this_month(self) -> int:
        """Estimated billable post reads this UTC month (X's own console is authoritative)."""
        month = utcnow().strftime("%Y-%m")
        row = self.conn.execute(
            "SELECT COALESCE(SUM(posts_billable), 0) FROM x_usage WHERE day LIKE ?",
            (f"{month}-%",),
        ).fetchone()
        return row[0]


def _utc(when: datetime) -> str:
    """Stored times are UTC isoformat strings, so a bound compares as text only in UTC."""
    return (when.astimezone(UTC) if when.tzinfo else when).isoformat()


def _brief_row(row: sqlite3.Row) -> dict:
    return {
        "date": row["date"],
        "generated_at": datetime.fromisoformat(row["generated_at"]),
        "model": row["model"],
        "input_count": row["input_count"],
        "payload": json.loads(row["payload"]) if row["payload"] is not None else None,
        "error": row["error"],
    }


def _digest_row(row: sqlite3.Row) -> dict:
    return {
        "date": row["date"],
        "generated_at": datetime.fromisoformat(row["generated_at"]),
        "window_start": datetime.fromisoformat(row["window_start"]),
        "window_end": datetime.fromisoformat(row["window_end"]),
        "items": json.loads(row["items"]),
        "dropped": row["dropped"],
    }


def _row_to_event(row: sqlite3.Row) -> Event:
    event = Event(
        schema_version=row["schema_version"],
        source=row["source"],
        kind=row["kind"],
        source_id=row["source_id"],
        url=row["url"],
        canonical_url=row["canonical_url"],
        title=row["title"],
        text=row["text"],
        author=row["author"],
        occurred_at=datetime.fromisoformat(row["occurred_at"]),
        observed_at=datetime.fromisoformat(row["first_seen_at"]),
        companies=json.loads(row["companies"]),
        categories=json.loads(row["categories"]),
        tags=json.loads(row["tags"]),
        metrics=json.loads(row["metrics"]),
        raw=json.loads(row["raw"]),
    )
    # The stored row is the record: keep its id as written rather than failing the whole read
    # on one row whose id was not derived (a hand-inserted or foreign row). Ids made by `Event`
    # are still checked when the event is built.
    event.id = row["id"]
    return event

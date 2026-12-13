"""Seed a store with the demo day's synthetic articles and build that day's digest.

    python scripts/demo/seed.py DB_PATH FIXTURE [CONFIG]

The fixture is `tests/fixtures/demo-day.json`: {"day": "YYYY-MM-DD", "articles": [...]}. Each
article is saved through `Store` as an RSS event seen `seen_minutes_before_cut` minutes before
the day's digest window ends, so the digest picks it up. Used by the behavioural tests and to
make a demo store; it makes no network call.
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

from ainews.config import MonitoringConfig, load_config
from ainews.digest import build_digest, window_end
from ainews.events import Event
from ainews.store import Store


def load_day(store: Store, cfg: MonitoringConfig, fixture: Path) -> date:
    """Save the fixture's articles and build its day's digest; return the day."""
    data = json.loads(Path(fixture).read_text())
    day = date.fromisoformat(data["day"])
    cut = window_end(cfg, day)
    for a in data["articles"]:
        seen = cut - timedelta(minutes=a["seen_minutes_before_cut"])
        store.save(
            Event(
                source="rss",
                kind="article",
                source_id=a["source_id"],
                url=a["url"],
                title=a["title"],
                tags=[f"feed:{a['feed']}", f"priority:{a['priority']}"],
                categories=[a["category"]],
                occurred_at=seen,
                observed_at=seen,
            )
        )
    build_digest(store, cfg, day)
    return day


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    db, fixture = Path(argv[0]), Path(argv[1])
    config = Path(argv[2]) if len(argv) == 3 else Path("config/monitoring.yaml")
    db.parent.mkdir(parents=True, exist_ok=True)
    with Store(db) as store:
        day = load_day(store, load_config(config), fixture)
        print(f"seeded {store.count()} events and the digest for {day} into {db}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""YC batch names: the config's slugs and the codes in Launch HN titles, both read as the batch
name the yc-oss API gives a company ("Fall 2026"). Used by the YC tab and the brief.
"""

from __future__ import annotations

import re

# YC batch codes in Launch HN titles: "Launch HN: Alter (YC S25) – ...". P is spring (P26 is
# Spring 2026); X was spring before 2026.
_SEASONS = {"W": "Winter", "P": "Spring", "X": "Spring", "S": "Summer", "F": "Fall"}
_LAUNCH = re.compile(r"^Launch HN:\s*(.+?)\s*\(YC ([WPXSF])(\d\d)\)")


def launch_of(title: str) -> tuple[str | None, str | None]:
    """(company name, batch name) from a Launch HN title, or (None, None)."""
    m = _LAUNCH.match(title)
    if not m:
        return None, None
    return m.group(1), f"{_SEASONS[m.group(2)]} 20{m.group(3)}"


def batch_name(slug: str) -> str:
    """`fall-2026` → `Fall 2026`, the way the yc-oss API writes a company's batch."""
    season, _, year = slug.partition("-")
    return f"{season.capitalize()} {year}"

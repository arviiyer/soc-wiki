"""First-run content: the starter templates and the home page."""

from __future__ import annotations

import sqlite3
from importlib import resources

from . import pages as pagelib
from .db import get_setting, set_setting
from .importer import split_front_matter


def seed_initial(conn: sqlite3.Connection) -> int:
    """Create the built-in pages once. They are ordinary pages afterwards: edit or delete freely."""
    if get_setting(conn, "seeded") is not None:
        return 0
    created = 0
    seed_dir = resources.files("socwiki").joinpath("seed")
    for entry in sorted(seed_dir.iterdir(), key=lambda e: e.name):
        if not entry.name.endswith(".md"):
            continue
        meta, body = split_front_matter(entry.read_text(encoding="utf-8"))
        if pagelib.get_page(conn, meta["path"]) is not None:
            continue
        pagelib.create_page(
            conn,
            path=meta["path"],
            title=meta["title"],
            body=body,
            doc_type=meta.get("type"),
            tags=meta.get("tags", []),
            review_interval_days=meta.get("review_interval_days"),
            author=None,
            comment="Starter content",
        )
        created += 1
    set_setting(conn, "seeded", "1")
    conn.commit()
    return created

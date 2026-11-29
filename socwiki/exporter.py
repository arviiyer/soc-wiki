"""Export pages as plain markdown files with YAML front matter (no lock-in)."""

from __future__ import annotations

import posixpath
import re
import sqlite3
import zipfile
from typing import IO

import yaml

from .config import Config
from .files import blob_path
from .pages import get_tags

_FILE_LINK = re.compile(r"(\]\(|src=[\"'])/files/(\d+)/([^)\s\"']+)")


def page_markdown(db: sqlite3.Connection, page: sqlite3.Row) -> str:
    """One page as a standalone .md file. The importer understands every key written here."""
    meta: dict = {"title": page["title"], "type": page["doc_type"], "status": page["status"]}
    tags = get_tags(db, page["id"])
    if tags:
        meta["tags"] = tags
    if page["owner_username"]:
        meta["owner"] = page["owner_username"]
    if page["review_interval_days"]:
        meta["review_interval_days"] = page["review_interval_days"]
    if page["last_reviewed_at"]:
        meta["last_reviewed"] = page["last_reviewed_at"]
    meta["updated"] = page["updated_at"]
    meta["updated_by"] = page["updated_by_name"]
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return f"---\n{front}---\n\n{page['body']}"


def export_zip(db: sqlite3.Connection, cfg: Config, out: IO[bytes]) -> dict:
    """Write every live page (and the attachments they use) into a zip. Returns counts."""
    from .pages import _PAGE_SELECT  # local import: keep the public surface of pages small

    pages = db.execute(_PAGE_SELECT + " WHERE p.deleted_at IS NULL ORDER BY p.path").fetchall()
    wanted_files: set[int] = set()

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for page in pages:
            doc_dir = posixpath.dirname(page["path"])

            def relink(match: re.Match) -> str:
                wanted_files.add(int(match.group(2)))
                target = f"_files/{match.group(2)}/{match.group(3)}"
                return match.group(1) + posixpath.relpath(target, start=doc_dir or ".")

            text = _FILE_LINK.sub(relink, page_markdown(db, page))
            archive.writestr(f"{page['path']}.md", text)

        written = 0
        for file_id in sorted(wanted_files):
            row = db.execute("SELECT id, filename, sha256 FROM attachments WHERE id = ?", (file_id,)).fetchone()
            if row is None:
                continue
            source = blob_path(cfg, row["sha256"])
            if source.exists():
                archive.write(source, f"_files/{row['id']}/{row['filename']}")
                written += 1

    return {"pages": len(pages), "files": written}

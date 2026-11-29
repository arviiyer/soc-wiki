"""Attachments: images and documents uploaded into pages.

Blobs are stored content-addressed under <data>/files/ and are only reachable
through /files/<id>/<name>, which requires a signed-in user.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

from werkzeug.utils import secure_filename

from .config import Config
from .util import utcnow

# Extension -> MIME type. Anything not listed is refused.
ALLOWED_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".csv": "text/csv",
    ".json": "application/json",
    ".yaml": "text/plain",
    ".yml": "text/plain",
    ".xml": "text/plain",
    ".md": "text/plain",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".vsdx": "application/vnd.ms-visio.drawing",
    ".drawio": "text/plain",
}
# Shown in the browser; everything else is sent as a download.
INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml"}


class UploadError(Exception):
    """A problem with an upload that the user can fix; the message is shown to them."""


def extension(filename: str) -> str:
    return os.path.splitext(filename)[1].lower()


def is_allowed(filename: str) -> bool:
    return extension(filename) in ALLOWED_TYPES


def attachment_url(attachment_id: int, filename: str) -> str:
    return f"/files/{attachment_id}/{quote(filename)}"


def blob_path(cfg: Config, sha256: str) -> Path:
    return cfg.files_dir / sha256[:2] / sha256


def store_attachment(
    db: sqlite3.Connection,
    cfg: Config,
    *,
    filename: str,
    data: bytes,
    user_id: int | None,
    page_id: int | None = None,
) -> dict:
    name = secure_filename(os.path.basename(filename.replace("\\", "/"))) or "file"
    ext = extension(name)
    if ext not in ALLOWED_TYPES:
        raise UploadError(f"“{ext or name}” files cannot be attached. Allowed: images, PDF, Office and text files.")
    if not data:
        raise UploadError("That file is empty.")
    if len(data) > cfg.max_upload_mb * 1024 * 1024:
        raise UploadError(f"That file is larger than the {cfg.max_upload_mb} MB limit.")

    digest = hashlib.sha256(data).hexdigest()
    mime = ALLOWED_TYPES[ext]
    existing = db.execute(
        "SELECT id, filename FROM attachments WHERE sha256 = ? AND filename = ?", (digest, name)
    ).fetchone()
    if existing is None:
        target = blob_path(cfg, digest)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.replace(tmp, target)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        cur = db.execute(
            "INSERT INTO attachments (page_id, filename, mime, size, sha256, uploaded_by, uploaded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (page_id, name, mime, len(data), digest, user_id, utcnow()),
        )
        attachment_id = cur.lastrowid
    else:
        attachment_id = existing["id"]

    return {
        "id": attachment_id,
        "filename": name,
        "url": attachment_url(attachment_id, name),
        "is_image": mime in INLINE_TYPES,
    }


def find_existing(db: sqlite3.Connection, filename: str, data: bytes) -> str | None:
    """URL of an identical attachment that is already stored, if any."""
    name = secure_filename(os.path.basename(filename.replace("\\", "/"))) or "file"
    row = db.execute(
        "SELECT id, filename FROM attachments WHERE sha256 = ? AND filename = ?",
        (hashlib.sha256(data).hexdigest(), name),
    ).fetchone()
    return attachment_url(row["id"], row["filename"]) if row else None


def delete_unreferenced(db: sqlite3.Connection, cfg: Config, attachment_ids) -> list[Path]:
    """Drop attachment rows that no remaining revision links to.

    Returns the blob files that no row uses any more. The caller deletes them only after
    committing, so a rolled-back transaction never leaves rows pointing at missing files.
    """
    blobs: list[Path] = []
    for attachment_id in sorted(attachment_ids):
        row = db.execute("SELECT id, sha256 FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
        if row is None:
            continue
        if db.execute("SELECT 1 FROM revisions WHERE body LIKE ? LIMIT 1", (f"%/files/{attachment_id}/%",)).fetchone():
            continue
        db.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
        if db.execute("SELECT 1 FROM attachments WHERE sha256 = ? LIMIT 1", (row["sha256"],)).fetchone() is None:
            blobs.append(blob_path(cfg, row["sha256"]))
    return blobs

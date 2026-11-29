"""Page model: create / update / move / delete, hierarchy, search, review tracking.

Functions take an open sqlite3 connection and never commit; the caller owns the
transaction so a request either fully succeeds or leaves nothing behind.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date
from dataclasses import dataclass, field
from urllib.parse import quote

from .config import DEFAULT_DOC_TYPES
from .markdown import WikiLinkResolver, render
from .util import (
    add_days,
    clean_text,
    heading_slug,
    humanize,
    normalize_body,
    normalize_path,
    parent_path,
    parse_tags,
    today,
    utcnow,
)

# Document types are configurable (SOCWIKI_DOC_TYPES); the app calls set_doc_types() at
# startup. The dict is updated in place, so everything holding a reference stays current.
DOC_TYPES: dict[str, str] = {}
DEFAULT_DOC_TYPE = "kb"
TYPE_HUE_COUNT = 8  # badge colours defined in app.css as .hue-0 to .hue-7

# Words people write in front matter ("type: alert runbook") -> built-in type keys.
_DOC_TYPE_ALIASES = {
    "runbook": "runbook", "alert runbook": "runbook", "alert": "runbook",
    "playbook": "playbook", "ir playbook": "playbook", "incident response": "playbook",
    "sop": "sop", "procedure": "sop", "policy": "sop",
    "kb": "kb", "kb article": "kb", "article": "kb", "knowledge base": "kb", "faq": "kb",
    "guide": "guide", "how-to": "guide", "howto": "guide", "tutorial": "guide",
    "reference": "reference", "ref": "reference",
}  # fmt: skip


def set_doc_types(pairs, default: str | None = None) -> None:
    """Install the configured (key, label) pairs; an unknown default falls back to the first."""
    global DEFAULT_DOC_TYPE
    DOC_TYPES.clear()
    DOC_TYPES.update(pairs)
    DEFAULT_DOC_TYPE = default if default in DOC_TYPES else next(iter(DOC_TYPES))


def type_hue(key: str) -> int | None:
    """Badge colour slot for a type: its position in the configured list."""
    keys = list(DOC_TYPES)
    return keys.index(key) % TYPE_HUE_COUNT if key in DOC_TYPES else None


def match_doc_type(raw) -> str | None:
    """Map a free-text type (front matter of an imported file) to a configured type key."""
    text = re.sub(r"\s+", " ", str(raw or "")).strip().lower()
    if not text:
        return None
    if text in DOC_TYPES:
        return text
    for key, label in DOC_TYPES.items():
        if label.lower() == text:
            return key
    alias = _DOC_TYPE_ALIASES.get(text)
    return alias if alias in DOC_TYPES else None


set_doc_types(DEFAULT_DOC_TYPES, "kb")

STATUSES = {"active": "Active", "draft": "Draft", "deprecated": "Deprecated"}
REVIEW_INTERVALS = [
    (0, "No review cycle"),
    (30, "Every 30 days"),
    (90, "Every 90 days"),
    (180, "Every 6 months"),
    (365, "Every year"),
]
TEMPLATE_ROOT = "templates"
HOME_PATH = "home"

MAX_TITLE = 200
MAX_BODY_CHARS = 1_000_000

_PAGE_SELECT = """
    SELECT p.*, o.display_name AS owner_name, o.username AS owner_username,
           rv.display_name AS reviewer_name, up.username AS updated_by_username
    FROM pages p
    LEFT JOIN users o ON o.id = p.owner_id
    LEFT JOIN users rv ON rv.id = p.last_reviewed_by
    LEFT JOIN users up ON up.id = p.updated_by
"""


class PageError(Exception):
    """A problem the user can fix; the message is shown to them."""


class PageExists(PageError):
    pass


class EditConflict(PageError):
    def __init__(self, current: sqlite3.Row):
        super().__init__("This page was changed by someone else while you were editing.")
        self.current = current


# --------------------------------------------------------------------------- lookups


def get_page(db: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    return db.execute(_PAGE_SELECT + " WHERE p.path = ? AND p.deleted_at IS NULL", (path,)).fetchone()


def get_page_by_id(db: sqlite3.Connection, page_id: int, *, include_deleted: bool = False) -> sqlite3.Row | None:
    sql = _PAGE_SELECT + " WHERE p.id = ?"
    if not include_deleted:
        sql += " AND p.deleted_at IS NULL"
    return db.execute(sql, (page_id,)).fetchone()


def get_tags(db: sqlite3.Connection, page_id: int) -> list[str]:
    rows = db.execute("SELECT tag FROM page_tags WHERE page_id = ? ORDER BY tag", (page_id,))
    return [r["tag"] for r in rows]


def get_redirect(db: sqlite3.Connection, path: str) -> str | None:
    row = db.execute("SELECT new_path FROM redirects WHERE old_path = ?", (path,)).fetchone()
    return row["new_path"] if row else None


def get_revision(db: sqlite3.Connection, page_id: int, rev: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT r.*, u.username AS author_username FROM revisions r LEFT JOIN users u ON u.id = r.author_id "
        "WHERE r.page_id = ? AND r.rev = ?",
        (page_id, rev),
    ).fetchone()


def list_revisions(db: sqlite3.Connection, page_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT r.id, r.rev, r.title, r.author_name, u.username AS author_username, r.comment, r.created_at, "
        "length(r.body) AS size FROM revisions r LEFT JOIN users u ON u.id = r.author_id "
        "WHERE r.page_id = ? ORDER BY r.rev DESC",
        (page_id,),
    ).fetchall()


# --------------------------------------------------------------------------- helpers


def _author(author) -> tuple[int | None, str]:
    if author is None:
        return None, "system"
    return author["id"], author["display_name"]


def _clean(title, body, doc_type, status, review_interval_days):
    title = clean_text(title, MAX_TITLE)
    if not title:
        raise PageError("Give the page a title.")
    body = normalize_body(body)
    if len(body) > MAX_BODY_CHARS:
        raise PageError(f"Page is too long ({len(body):,} characters; the limit is {MAX_BODY_CHARS:,}).")
    doc_type = doc_type if doc_type in DOC_TYPES else DEFAULT_DOC_TYPE
    status = status if status in STATUSES else "active"
    try:
        interval = int(review_interval_days or 0)
    except (TypeError, ValueError):
        interval = 0
    if not 0 <= interval <= 3650:
        raise PageError("Review interval must be between 0 and 3650 days.")
    return title, body, doc_type, status, (interval or None)


def _review_due(interval: int | None, last_reviewed_at: str | None, created_at: str) -> str | None:
    if not interval:
        return None
    return add_days(last_reviewed_at or created_at, interval)


def _set_tags(db: sqlite3.Connection, page_id: int, tags) -> None:
    db.execute("DELETE FROM page_tags WHERE page_id = ?", (page_id,))
    db.executemany(
        "INSERT OR IGNORE INTO page_tags (page_id, tag) VALUES (?, ?)",
        [(page_id, t) for t in parse_tags(tags)],
    )


def make_resolver(db: sqlite3.Connection, current_path: str | None, collect: set[str] | None = None) -> WikiLinkResolver:
    """Resolve [[targets]]: by page title first, then as a path (absolute, or next to this page)."""

    def lookup(path: str):
        return db.execute(
            "SELECT path, title FROM pages WHERE path = ? AND deleted_at IS NULL", (path,)
        ).fetchone()

    def resolve(target: str) -> tuple[str, bool, str]:
        name, _, fragment = target.partition("#")
        name = name.strip()
        anchor = f"#{heading_slug(fragment)}" if fragment.strip() else ""
        if not name:  # [[#section]] on the same page
            return anchor or "#", True, fragment.strip()

        row = None
        candidates: list[str] = []
        if not name.startswith("/"):
            row = db.execute(
                "SELECT path, title FROM pages WHERE title = ? COLLATE NOCASE AND deleted_at IS NULL "
                "ORDER BY length(path), path LIMIT 1",
                (name,),
            ).fetchone()
        if row is None:
            try:
                absolute = normalize_path(name)
            except ValueError:
                return "#", False, name
            parent = parent_path(current_path) if current_path else ""
            relative = f"{parent}/{absolute}" if parent else absolute
            if name.startswith("/"):
                candidates = [absolute]
            elif "/" in name:
                candidates = [absolute, relative]
            else:
                candidates = [relative, absolute]
            for candidate in dict.fromkeys(candidates):
                row = lookup(candidate)
                if row:
                    break

        if row:
            if collect is not None:
                collect.add(row["path"])
            return f"/w/{row['path']}{anchor}", True, row["title"]

        wanted = candidates[0]
        if collect is not None:
            collect.add(wanted)
        looks_like_path = "/" in name or name == name.lower() and "-" in name
        title = humanize(wanted.rsplit("/", 1)[-1]) if looks_like_path else name
        return f"/new?path={quote(wanted)}&title={quote(title)}", False, title

    return resolve


def render_page(db: sqlite3.Connection, body: str, path: str | None):
    return render(body, resolve_wikilink=make_resolver(db, path), current_path=path)


def index_page(db: sqlite3.Connection, page_id: int) -> None:
    """Refresh the full-text index and outgoing-link table for one page."""
    db.execute("DELETE FROM pages_fts WHERE rowid = ?", (page_id,))
    db.execute("DELETE FROM page_links WHERE from_id = ?", (page_id,))
    page = db.execute(
        "SELECT id, path, title, body FROM pages WHERE id = ? AND deleted_at IS NULL", (page_id,)
    ).fetchone()
    if page is None:
        return
    db.execute(
        "INSERT INTO pages_fts (rowid, title, path, tags, body) VALUES (?, ?, ?, ?, ?)",
        (page_id, page["title"], page["path"].replace("/", " "), " ".join(get_tags(db, page_id)), page["body"]),
    )
    links: set[str] = set()
    rendered = render(
        page["body"], resolve_wikilink=make_resolver(db, page["path"], links), current_path=page["path"]
    )
    links |= rendered.links
    links.discard(page["path"])
    db.executemany(
        "INSERT OR IGNORE INTO page_links (from_id, to_path) VALUES (?, ?)",
        [(page_id, target) for target in sorted(links)],
    )


def audit(db: sqlite3.Connection, user, action: str, target: str = "", detail: str = "", ip: str | None = None) -> None:
    db.execute(
        "INSERT INTO audit_log (ts, user_id, username, action, target, detail, ip) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            utcnow(),
            user["id"] if user is not None else None,
            user["username"] if user is not None else None,
            action,
            target,
            detail[:500],
            ip,
        ),
    )


# --------------------------------------------------------------------------- mutations


def create_page(
    db: sqlite3.Connection,
    *,
    path: str,
    title: str,
    body: str,
    doc_type: str | None = None,
    status: str = "active",
    tags=(),
    owner_id: int | None = None,
    review_interval_days: int | None = None,
    last_reviewed_at: str | None = None,
    author=None,
    comment: str = "",
) -> int:
    path = normalize_path(path)
    title, body, doc_type, status, interval = _clean(title, body, doc_type, status, review_interval_days)
    if get_page(db, path) is not None:
        raise PageExists(f"A page already exists at /{path}.")
    author_id, author_name = _author(author)
    now = utcnow()
    cur = db.execute(
        """INSERT INTO pages (path, title, body, doc_type, status, owner_id, rev, created_by, created_at,
                              updated_by, updated_by_name, updated_at, review_interval_days,
                              last_reviewed_at, review_due)
           VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            path, title, body, doc_type, status, owner_id, author_id, now, author_id, author_name, now,
            interval, last_reviewed_at, _review_due(interval, last_reviewed_at, now),
        ),
    )  # fmt: skip
    page_id = cur.lastrowid
    db.execute(
        "INSERT INTO revisions (page_id, rev, title, body, author_id, author_name, comment, created_at) "
        "VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
        (page_id, title, body, author_id, author_name, clean_text(comment, 300) or "Created page", now),
    )
    _set_tags(db, page_id, tags)
    # The path is a real page now; a stale redirect from an earlier move must not shadow it.
    db.execute("DELETE FROM redirects WHERE old_path = ?", (path,))
    index_page(db, page_id)
    return page_id


def update_page(
    db: sqlite3.Connection,
    page: sqlite3.Row,
    *,
    title: str,
    body: str,
    doc_type: str,
    status: str,
    tags,
    owner_id: int | None,
    review_interval_days: int | None,
    author=None,
    comment: str = "",
    base_rev: int | None = None,
    mark_reviewed: bool = False,
) -> bool:
    """Save an edit. Returns True when the content changed (a new revision was recorded)."""
    current = get_page_by_id(db, page["id"])
    if current is None:
        raise PageError("This page no longer exists.")
    if base_rev is not None and base_rev != current["rev"]:
        raise EditConflict(current)
    title, body, doc_type, status, interval = _clean(title, body, doc_type, status, review_interval_days)
    author_id, author_name = _author(author)
    now = utcnow()
    changed = title != current["title"] or body != current["body"]
    rev = current["rev"] + 1 if changed else current["rev"]

    reviewed_at, reviewed_by = current["last_reviewed_at"], current["last_reviewed_by"]
    if mark_reviewed:
        reviewed_at, reviewed_by = now, author_id

    db.execute(
        """UPDATE pages SET title = ?, body = ?, doc_type = ?, status = ?, owner_id = ?, rev = ?,
                            review_interval_days = ?, last_reviewed_at = ?, last_reviewed_by = ?,
                            review_due = ?
           WHERE id = ?""",
        (
            title, body, doc_type, status, owner_id, rev, interval, reviewed_at, reviewed_by,
            _review_due(interval, reviewed_at, current["created_at"]), current["id"],
        ),
    )  # fmt: skip
    if changed:
        db.execute(
            "UPDATE pages SET updated_by = ?, updated_by_name = ?, updated_at = ? WHERE id = ?",
            (author_id, author_name, now, current["id"]),
        )
        db.execute(
            "INSERT INTO revisions (page_id, rev, title, body, author_id, author_name, comment, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (current["id"], rev, title, body, author_id, author_name, clean_text(comment, 300), now),
        )
    _set_tags(db, current["id"], tags)
    index_page(db, current["id"])
    return changed


def mark_reviewed(db: sqlite3.Connection, page: sqlite3.Row, user) -> None:
    now = utcnow()
    db.execute(
        "UPDATE pages SET last_reviewed_at = ?, last_reviewed_by = ?, review_due = ? WHERE id = ?",
        (now, user["id"], _review_due(page["review_interval_days"], now, page["created_at"]), page["id"]),
    )


def restore_revision(db: sqlite3.Connection, page: sqlite3.Row, rev: int, author) -> bool:
    old = get_revision(db, page["id"], rev)
    if old is None:
        raise PageError(f"Revision {rev} does not exist.")
    return update_page(
        db, page,
        title=old["title"], body=old["body"], doc_type=page["doc_type"], status=page["status"],
        tags=get_tags(db, page["id"]), owner_id=page["owner_id"],
        review_interval_days=page["review_interval_days"], author=author,
        comment=f"Restored revision {rev}",
    )  # fmt: skip


def descendants(db: sqlite3.Connection, path: str) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT id, path, title FROM pages WHERE deleted_at IS NULL AND path LIKE ? ORDER BY path",
        (path + "/%",),
    ).fetchall()


def move_page(db: sqlite3.Connection, page: sqlite3.Row, new_path: str, *, with_children: bool = True) -> list[tuple[str, str]]:
    """Move a page (and optionally everything beneath it). Old URLs become redirects."""
    old_path = page["path"]
    new_path = normalize_path(new_path)
    if new_path == old_path:
        raise PageError("That is where the page already is.")
    moves = [(page["id"], old_path, new_path)]
    if with_children:
        if new_path.startswith(old_path + "/"):
            raise PageError("A page cannot be moved underneath itself together with its child pages.")
        for child in descendants(db, old_path):
            target = new_path + child["path"][len(old_path):]
            normalize_path(target)  # depth / length limits still apply after the move
            moves.append((child["id"], child["path"], target))

    moving_ids = {m[0] for m in moves}
    for _, _, target in moves:
        occupant = get_page(db, target)
        if occupant is not None and occupant["id"] not in moving_ids:
            raise PageExists(f"A page already exists at /{target}.")

    now = utcnow()
    for page_id, old, new in moves:
        db.execute("UPDATE pages SET path = ? WHERE id = ?", (new, page_id))
        db.execute("DELETE FROM redirects WHERE old_path = ?", (new,))
        db.execute("UPDATE redirects SET new_path = ? WHERE new_path = ?", (new, old))
        db.execute(
            "INSERT OR REPLACE INTO redirects (old_path, new_path, created_at) VALUES (?, ?, ?)",
            (old, new, now),
        )
    for page_id, _, _ in moves:
        index_page(db, page_id)
    return [(old, new) for _, old, new in moves]


def delete_page(db: sqlite3.Connection, page: sqlite3.Row, user) -> None:
    """Soft delete: the page and its history go to the trash, where an admin can restore them."""
    db.execute(
        "UPDATE pages SET deleted_at = ?, deleted_by = ? WHERE id = ?",
        (utcnow(), user["id"] if user is not None else None, page["id"]),
    )
    index_page(db, page["id"])


def restore_page(db: sqlite3.Connection, page_id: int) -> sqlite3.Row:
    page = get_page_by_id(db, page_id, include_deleted=True)
    if page is None or page["deleted_at"] is None:
        raise PageError("That page is not in the trash.")
    if get_page(db, page["path"]) is not None:
        raise PageExists(f"Another page now lives at /{page['path']}. Move it first, then restore.")
    db.execute("UPDATE pages SET deleted_at = NULL, deleted_by = NULL WHERE id = ?", (page_id,))
    db.execute("DELETE FROM redirects WHERE old_path = ?", (page["path"],))
    index_page(db, page_id)
    return page


_FILE_REF = re.compile(r"/files/(\d+)/")


def attachment_refs(db: sqlite3.Connection, page_id: int) -> set[int]:
    """Ids of the attachments that any revision of this page links to."""
    ids: set[int] = set()
    for row in db.execute("SELECT body FROM revisions WHERE page_id = ?", (page_id,)):
        ids.update(int(found) for found in _FILE_REF.findall(row["body"]))
    return ids


def purge_page(db: sqlite3.Connection, page_id: int) -> sqlite3.Row:
    page = get_page_by_id(db, page_id, include_deleted=True)
    if page is None or page["deleted_at"] is None:
        raise PageError("Only pages in the trash can be permanently deleted.")
    db.execute("DELETE FROM pages_fts WHERE rowid = ?", (page_id,))
    db.execute("DELETE FROM pages WHERE id = ?", (page_id,))
    return page


# --------------------------------------------------------------------------- hierarchy


@dataclass
class Node:
    name: str
    path: str
    title: str | None = None      # None => no page here, just a folder implied by deeper pages
    doc_type: str | None = None
    status: str | None = None
    updated_at: str | None = None
    children: list["Node"] = field(default_factory=list)
    count: int = 0                # pages at or below this node

    @property
    def label(self) -> str:
        return self.title or humanize(self.name)

    @property
    def is_page(self) -> bool:
        return self.title is not None


@dataclass
class Tree:
    roots: list[Node]
    index: dict[str, Node]

    def get(self, path: str) -> Node | None:
        return self.index.get(path)


def build_tree(db: sqlite3.Connection) -> Tree:
    rows = db.execute(
        "SELECT path, title, doc_type, status, updated_at FROM pages WHERE deleted_at IS NULL ORDER BY path"
    ).fetchall()
    index: dict[str, Node] = {}
    roots: list[Node] = []

    def ensure(path: str) -> Node:
        node = index.get(path)
        if node is None:
            node = index[path] = Node(name=path.rsplit("/", 1)[-1], path=path)
            parent = parent_path(path)
            (ensure(parent).children if parent else roots).append(node)
        return node

    for row in rows:
        node = ensure(row["path"])
        node.title, node.doc_type, node.status, node.updated_at = (
            row["title"], row["doc_type"], row["status"], row["updated_at"],
        )  # fmt: skip

    def finish(nodes: list[Node]) -> int:
        nodes.sort(key=lambda n: (n.path == TEMPLATE_ROOT, n.label.lower()))
        total = 0
        for node in nodes:
            node.count = (1 if node.is_page else 0) + finish(node.children)
            total += node.count
        return total

    finish(roots)
    return Tree(roots=roots, index=index)


def list_templates(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute(
        "SELECT path, title, body, doc_type, review_interval_days FROM pages "
        "WHERE deleted_at IS NULL AND path LIKE ? AND path NOT LIKE ? ORDER BY title",
        (TEMPLATE_ROOT + "/%", TEMPLATE_ROOT + "/%/%"),
    ).fetchall()
    templates = []
    for row in rows:
        # Seeded templates describe themselves in a leading HTML comment (invisible when rendered).
        text = row["body"].lstrip()  # string search, not a regex: template bodies are user content
        end = text.find("-->", 4, 4004) if text.startswith("<!--") else -1
        description = " ".join(text[4:end].split()) if end != -1 else ""
        templates.append({**dict(row), "description": description[:200]})
    return templates


# --------------------------------------------------------------------------- listings


def recent_changes(db: sqlite3.Connection, limit: int = 50, offset: int = 0) -> list[sqlite3.Row]:
    return db.execute(
        """SELECT r.rev, r.author_name, u.username AS author_username, r.comment, r.created_at,
                  p.path, p.title, p.doc_type
           FROM revisions r JOIN pages p ON p.id = r.page_id
           LEFT JOIN users u ON u.id = r.author_id
           WHERE p.deleted_at IS NULL
           ORDER BY r.id DESC LIMIT ? OFFSET ?""",
        (limit, offset),
    ).fetchall()


def recently_updated(db: sqlite3.Connection, limit: int = 8) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT path, title, doc_type, status, updated_at, updated_by_name FROM pages "
        "WHERE deleted_at IS NULL AND path NOT LIKE ? AND path != ? ORDER BY updated_at DESC, id DESC LIMIT ?",
        (TEMPLATE_ROOT + "/%", HOME_PATH, limit),
    ).fetchall()


def needs_review(db: sqlite3.Connection, within_days: int = 0, limit: int = 500) -> list[sqlite3.Row]:
    """Pages whose review date has passed (or will within N days), most overdue first."""
    horizon = add_days(utcnow(), within_days)
    return db.execute(
        _PAGE_SELECT + """ WHERE p.deleted_at IS NULL AND p.status != 'deprecated'
                            AND p.review_due IS NOT NULL AND p.review_due <= ?
                            AND p.path NOT LIKE ?
                          ORDER BY p.review_due, p.title LIMIT ?""",
        (horizon, TEMPLATE_ROOT + "/%", limit),
    ).fetchall()


def review_state(page) -> dict | None:
    """How a page stands against its review cycle, for badges and banners."""
    if not page["review_due"] or page["status"] == "deprecated":
        return None
    days = (date.fromisoformat(page["review_due"]) - today()).days
    return {"due": page["review_due"], "days": days, "overdue": days < 0, "soon": 0 <= days <= 14}


def tag_counts(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT t.tag, COUNT(*) AS n FROM page_tags t JOIN pages p ON p.id = t.page_id "
        "WHERE p.deleted_at IS NULL GROUP BY t.tag ORDER BY t.tag"
    ).fetchall()


def pages_with_tag(db: sqlite3.Connection, tag: str) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT p.path, p.title, p.doc_type, p.status, p.updated_at FROM pages p "
        "JOIN page_tags t ON t.page_id = p.id WHERE t.tag = ? AND p.deleted_at IS NULL ORDER BY p.title",
        (tag,),
    ).fetchall()


def backlinks(db: sqlite3.Connection, path: str) -> list[sqlite3.Row]:
    return db.execute(
        """SELECT DISTINCT p.path, p.title FROM page_links l JOIN pages p ON p.id = l.from_id
           WHERE p.deleted_at IS NULL AND p.path != ?
             AND (l.to_path = ? OR l.to_path IN (SELECT old_path FROM redirects WHERE new_path = ?))
           ORDER BY p.title""",
        (path, path, path),
    ).fetchall()


def stats(db: sqlite3.Connection) -> dict:
    row = db.execute(
        "SELECT COUNT(*) AS pages, COUNT(DISTINCT updated_by) AS editors FROM pages "
        "WHERE deleted_at IS NULL AND path NOT LIKE ? AND path != ?",
        (TEMPLATE_ROOT + "/%", HOME_PATH),
    ).fetchone()
    return {"pages": row["pages"], "editors": row["editors"]}


# --------------------------------------------------------------------------- search

_FILTER_KEYS = ("tag", "type", "status", "owner")
_SUFFIXES = ("ations", "ation", "ings", "ions", "ing", "ion", "ies", "ed", "es", "s", "e", "y")


def _stem(word: str) -> str:
    """Crude suffix stripping so 'isolating' finds 'isolate' / 'isolation' via prefix match."""
    if len(word) < 5 or not word.isalpha() or not word.isascii():
        return word
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def parse_query(query: str) -> tuple[dict[str, list[str]], list[tuple[str, bool]]]:
    """Split a search box query into field filters (tag:x type:y) and (term, is_phrase) pairs."""
    filters: dict[str, list[str]] = {}
    terms: list[tuple[str, bool]] = []
    for match in re.finditer(r'"([^"]*)"|(\S+)', query or ""):
        if match.group(1) is not None:
            if match.group(1).strip():
                terms.append((match.group(1).strip(), True))
            continue
        word = match.group(2)
        key, sep, value = word.partition(":")
        if sep and value and key.lower() in _FILTER_KEYS:
            filters.setdefault(key.lower(), []).append(value.lower())
        else:
            terms.append((word, False))
    return filters, terms


def build_match(terms: list[tuple[str, bool]], operator: str = " ") -> str:
    """Turn user terms into a safe FTS5 MATCH expression (everything is quoted)."""
    parts: list[str] = []
    for i, (term, is_phrase) in enumerate(terms):
        text = term.replace('"', " ").strip()
        if not re.search(r"\w", text):
            continue
        if is_phrase:
            parts.append(f'"{text}"')
        elif text.isalpha():
            parts.append(f'"{_stem(text.lower())}"*')
        else:
            # IDs, hashes, IPs, CVEs: match exactly; prefix only while it is still being typed.
            parts.append(f'"{text}"' + ("*" if i == len(terms) - 1 else ""))
    return operator.join(parts)


def _snippet_parts(snippet: str) -> list[tuple[str, bool]]:
    snippet = re.sub(r"\]\([^)\s]*\)?", " ", snippet)          # link targets
    snippet = re.sub(r"<!--.*?(-->|$)|<[^>\x02\x03]{0,80}>", " ", snippet, flags=re.S)
    snippet = re.sub(r":?-{3,}:?", " ", snippet)              # table rules and horizontal rules
    snippet = re.sub(r"[*`~]+", "", snippet)                  # emphasis and code marks
    snippet = re.sub(r"[#>|\[\]]+", " ", snippet)
    snippet = re.sub(r"\s+", " ", snippet).strip()
    snippet = re.sub(r" ([,.;:!?)])", r"\1", snippet)
    parts: list[tuple[str, bool]] = []
    for chunk in re.split(r"(\x02[^\x02\x03]*\x03)", snippet):
        if chunk.startswith("\x02") and chunk.endswith("\x03"):
            parts.append((chunk[1:-1], True))
        elif chunk:
            parts.append((chunk.replace("\x02", "").replace("\x03", ""), False))
    return parts


def search(db: sqlite3.Connection, query: str, limit: int = 40) -> list[dict]:
    filters, terms = parse_query(query)
    where = ["p.deleted_at IS NULL"]
    params: list = []
    for value in filters.get("type", []):
        where.append("p.doc_type = ?")
        params.append(value)
    for value in filters.get("status", []):
        where.append("p.status = ?")
        params.append(value)
    for value in filters.get("tag", []):
        where.append("EXISTS (SELECT 1 FROM page_tags t WHERE t.page_id = p.id AND t.tag = ?)")
        params.append(value)
    for value in filters.get("owner", []):
        where.append("p.owner_id IN (SELECT id FROM users WHERE username = ? COLLATE NOCASE)")
        params.append(value)
    where_sql = " AND ".join(where)

    rows: list[sqlite3.Row] = []
    match_all = build_match(terms, " ")
    if match_all:
        sql = f"""SELECT p.path, p.title, p.doc_type, p.status, p.updated_at,
                         snippet(pages_fts, 3, char(2), char(3), ' … ', 30) AS snip
                  FROM pages_fts JOIN pages p ON p.id = pages_fts.rowid
                  WHERE pages_fts MATCH ? AND {where_sql}
                  ORDER BY (p.status = 'deprecated'), bm25(pages_fts, 10.0, 3.0, 6.0, 1.0)
                  LIMIT ?"""
        attempts = [match_all]
        if len(terms) > 1:
            attempts.append(build_match(terms, " OR "))  # nothing has every word: fall back to any
        for expression in attempts:
            try:
                rows = db.execute(sql, (expression, *params, limit)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            if rows:
                break
    elif filters:
        rows = db.execute(
            f"""SELECT p.path, p.title, p.doc_type, p.status, p.updated_at, substr(p.body, 1, 240) AS snip
                FROM pages p WHERE {where_sql} ORDER BY p.title LIMIT ?""",
            (*params, limit),
        ).fetchall()

    return [
        {
            "path": r["path"],
            "title": r["title"],
            "doc_type": r["doc_type"],
            "status": r["status"],
            "updated_at": r["updated_at"],
            "snippet": _snippet_parts(r["snip"] or ""),
        }
        for r in rows
    ]

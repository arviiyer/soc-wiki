"""Bulk import of existing markdown documents.

Input is a set of files (uploaded individually, as a folder, or as a zip; or a
directory on the server via the CLI). The import runs in two steps so nothing
is written blind:

  build_plan()  parse everything, decide where each document would go, rewrite
                links between the imported documents and to their images
  apply_plan()  create / update the pages and store the attachments they use

Folder structure becomes page hierarchy. YAML front matter (title, tags, type,
owner, status, review_interval_days, last_reviewed) is honoured when present.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import sqlite3
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

import yaml

from . import pages as pagelib
from .config import Config
from .files import UploadError, find_existing, is_allowed, store_attachment
from .util import heading_slug, humanize, normalize_body, normalize_path, parse_tags, slugify, utcnow

MARKDOWN_EXT = {".md", ".markdown", ".mdown"}
INDEX_NAMES = {"readme", "index", "_index"}
MAX_FILES = 3000
MAX_FRONT_MATTER = 20_000
MAX_META_LIST = 50                         # items kept from a front-matter list (tags)
MAX_ZIP_ENTRIES = 20_000
MAX_ZIP_DIRECTORY_BYTES = 4 * 1024 * 1024  # a zip's central directory, checked before parsing
STAGING_MAX_AGE = 24 * 3600
_PLACEHOLDER = "socwiki-asset:{}"



class ImportProblem(Exception):
    """The import cannot proceed; the message is shown to the user."""


@dataclass
class Source:
    relpath: str
    data: bytes


# --------------------------------------------------------------------------- collecting input


def clean_relpath(name: str) -> str | None:
    """Normalise an archive / upload file name; None for anything we will not touch."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if any(p.startswith(".") or p == "__MACOSX" for p in parts):
        return None  # dotfiles, .git, macOS resource forks
    return "/".join(parts)


def _suffix(relpath: str) -> str:
    return PurePosixPath(relpath).suffix.lower()


def _wanted(relpath: str) -> bool:
    return _suffix(relpath) in MARKDOWN_EXT or is_allowed(relpath)


class _Collector:
    def __init__(self, max_total: int):
        self.max_total = max_total
        self.total = 0
        self.sources: dict[str, Source] = {}
        self.skipped: list[dict] = []

    def skip(self, name: str, reason: str) -> None:
        self.skipped.append({"source": name, "reason": reason})

    def add(self, name: str, read) -> None:
        relpath = clean_relpath(name)
        if relpath is None:
            return
        if not _wanted(relpath):
            self.skip(relpath, "not markdown or a supported attachment type")
            return
        if len(self.sources) >= MAX_FILES:
            raise ImportProblem(f"Too many files in one import (the limit is {MAX_FILES:,}). Split it up.")
        data = read()
        self.total += len(data)
        if self.total > self.max_total:
            raise ImportProblem(
                f"This import is larger than the {self.max_total // (1024 * 1024)} MB limit. Split it up."
            )
        self.sources[relpath] = Source(relpath, data)

    def add_zip(self, data: bytes, label: str) -> None:
        directory = _zip_directory_size(data)
        if directory is not None and directory > MAX_ZIP_DIRECTORY_BYTES:
            raise ImportProblem(f"“{label}” lists too many files to import at once. Split it up.")
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ImportProblem(f"“{label}” is not a readable zip file.")
        with archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES:
                raise ImportProblem(f"“{label}” holds more than {MAX_ZIP_ENTRIES:,} entries. Split it up.")
            for info in entries:
                if info.is_dir():
                    continue
                remaining = self.max_total - self.total

                def read(info=info, remaining=remaining) -> bytes:
                    # Never trust the declared size: read with a hard cap (zip bombs).
                    with archive.open(info) as member:
                        chunk = member.read(remaining + 1)
                    if len(chunk) > remaining:
                        raise ImportProblem(
                            f"This import expands to more than the {self.max_total // (1024 * 1024)} MB limit."
                        )
                    return chunk

                self.add(info.filename, read)

    def result(self) -> tuple[list[Source], list[dict]]:
        sources = list(self.sources.values())
        # A zip or folder upload usually wraps everything in one top-level directory; drop it.
        firsts = {s.relpath.split("/", 1)[0] for s in sources}
        if sources and len(firsts) == 1 and all("/" in s.relpath for s in sources):
            for s in sources:
                s.relpath = s.relpath.split("/", 1)[1]
        return sources, self.skipped


def sources_from_uploads(uploads, *, max_total: int) -> tuple[list[Source], list[dict]]:
    """uploads: iterable of (filename, bytes). Zip files among them are expanded."""
    collector = _Collector(max_total)
    for filename, data in uploads:
        if not filename:
            continue
        if filename.lower().endswith(".zip"):
            collector.add_zip(data, filename)
        else:
            collector.add(filename, lambda data=data: data)
    return collector.result()


def _zip_directory_size(data: bytes) -> int | None:
    """Size of a zip's central directory, read from its end record before anything parses it.

    zipfile builds an object for every entry up front, so a small zip holding hundreds of
    thousands of empty entries could use a lot of memory before any other limit applies.
    """
    tail = data[-(65536 + 22):]
    at = tail.rfind(b"PK\x05\x06")
    if at == -1 or at + 22 > len(tail):
        return None
    size = int.from_bytes(tail[at + 12:at + 16], "little")
    if size == 0xFFFFFFFF:  # zip64: the real size is in the zip64 end record
        locator = tail.rfind(b"PK\x06\x07", 0, at)
        if locator == -1:
            return None
        offset = int.from_bytes(tail[locator + 8:locator + 16], "little")
        record = data[offset:offset + 56]
        if record[:4] != b"PK\x06\x06":
            return None
        size = int.from_bytes(record[40:48], "little")
    return size


def _walk_files(root: Path, collector: _Collector) -> list[tuple[Path, str]]:
    """Regular files under root. Symbolic links are skipped: one could point anywhere on the server."""
    found: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):  # does not descend into linked directories
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not Path(dirpath, d).is_symlink())
        for name in filenames:
            full = Path(dirpath, name)
            relpath = full.relative_to(root).as_posix()
            if full.is_symlink():
                collector.skip(relpath, "symbolic link (not followed)")
            elif full.is_file():
                found.append((full, relpath))
    return sorted(found, key=lambda item: item[1])


def sources_from_path(path: Path, *, max_total: int) -> tuple[list[Source], list[dict]]:
    """A directory tree, a zip, or a single markdown file on the server (CLI import)."""
    collector = _Collector(max_total)
    if path.is_dir():
        for file, relpath in _walk_files(path, collector):
            collector.add(relpath, file.read_bytes)
    elif path.suffix.lower() == ".zip":
        collector.add_zip(path.read_bytes(), path.name)
    elif path.is_file():
        collector.add(path.name, path.read_bytes)
    else:
        raise ImportProblem(f"{path} does not exist.")
    return collector.result()


# --------------------------------------------------------------------------- parsing documents

_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(.*?)\n(?:---|\.\.\.)[ \t]*(?:\n|\Z)", re.S)
_META_SCALARS = (str, int, float, bool, datetime.date)  # datetime.datetime is a date too


class _FrontMatterLoader(yaml.SafeLoader):
    """SafeLoader without aliases: a few hundred bytes of nested '*refs' can expand to gigabytes."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("aliases are not allowed in front matter")
        return super().compose_node(parent, index)


def _meta_value(value):
    """Keep scalars and flat lists of scalars; nested structures in front matter are ignored."""
    if value is None or isinstance(value, _META_SCALARS):
        return value
    if isinstance(value, list):
        return [item for item in value[:MAX_META_LIST] if isinstance(item, _META_SCALARS)]
    return None


def decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def split_front_matter(text: str) -> tuple[dict, str]:
    match = _FRONT_MATTER.match(text)
    if not match or len(match.group(1)) > MAX_FRONT_MATTER:
        return {}, text
    try:
        meta = yaml.load(match.group(1), Loader=_FrontMatterLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    cleaned = {
        str(key).strip().lower()[:64]: _meta_value(value)
        for key, value in meta.items()
        if isinstance(key, (str, int))
    }
    return cleaned, text[match.end():]


def _leading_h1(body: str) -> tuple[str, int] | None:
    """The first block if it is a level-1 heading: (its text, the offset just after it).

    Plain string handling, not a regex: a crafted heading must not make import slow.
    """
    length, pos = len(body), 0
    while True:  # skip blank lines
        end = body.find("\n", pos)
        end = length if end == -1 else end
        if body[pos:end].strip():
            break
        if end >= length:
            return None
        pos = end + 1
    line = body[pos:end]
    stripped = line.lstrip(" \t")
    if stripped.startswith(("# ", "#\t")):
        text = stripped[1:].strip()
        closing = text.rstrip("#")
        if closing != text and (not closing or closing[-1] in " \t"):
            text = closing.rstrip()  # an optional closing sequence: "# Title ##"
        return text, min(end + 1, length)
    if end < length and not stripped.startswith("#"):  # setext: a line underlined with "="
        next_end = body.find("\n", end + 1)
        next_end = length if next_end == -1 else next_end
        underline = body[end + 1:next_end].strip()
        if underline and not underline.strip("="):
            return line.strip(), min(next_end + 1, length)
    return None


def _plain(markdown_inline: str) -> str:
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", markdown_inline)
    return re.sub(r"[*_`]+", "", text).strip()


def derive_title(meta: dict, body: str, relpath: str) -> tuple[str, str]:
    """Title from front matter, else the leading H1, else the file name. Returns (title, body)."""
    title = str(meta.get("title") or "").strip()
    found = _leading_h1(body)
    if found and found[0]:
        heading = _plain(found[0][:1000])
        if not title:
            title = heading
        if heading.lower() == title.lower():
            body = body[found[1]:]  # the wiki shows the title itself; do not repeat it
    if not title:
        path = PurePosixPath(relpath)
        stem = path.stem if path.stem.lower() not in INDEX_NAMES or not path.parent.name else path.parent.name
        title = humanize(re.sub(r"[_\-]+", " ", stem).strip() or "Untitled")
    return title[: pagelib.MAX_TITLE], body


def target_path(parent: str, relpath: str, meta: dict) -> str:
    path = PurePosixPath(relpath)
    segments = list(path.parent.parts)
    if path.stem.lower() not in INDEX_NAMES:  # README.md / index.md become the folder's own page
        segments.append(str(meta.get("slug") or path.stem))
    slugs = [s for s in (slugify(seg) for seg in segments) if s]
    full = "/".join(([parent] if parent else []) + slugs)
    return normalize_path(full or slugify(path.stem))


def _timestamp(value) -> str | None:
    """Front-matter dates come back from YAML as date / datetime / str."""
    if value is None or value == "":
        return None
    text = value.isoformat() if hasattr(value, "isoformat") else str(value).strip()
    match = re.match(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}:\d{2}))?", text)
    if not match:
        return None
    return f"{match.group(1)}T{match.group(2) or '00:00:00'}Z"


def _int(value) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number <= 3650 else None


# --------------------------------------------------------------------------- link rewriting

_INLINE_LINK = re.compile(r"(\]\()[ \t]*(<[^>\n]+>|[^)\s]+)")
_REFERENCE_DEF = re.compile(r"^( {0,3}\[[^\]\n]+\]:[ \t]*)(<[^>\n]+>|\S+)", re.M)
# Find an <img> tag first (it cannot contain "<", so an unclosed one fails at the next tag),
# then its src inside it. Two bounded steps keep this linear with a small constant.
_IMG_TAG = re.compile(r"<img\b[^<>]{0,2000}>", re.I)
_SRC_ATTR = re.compile(r"(\bsrc\s{0,64}=\s{0,64})([\"'])([^\"'<>\n]{0,2048})\2", re.I)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _outside_code(body: str, transform) -> str:
    """Apply transform() to the parts of a markdown document that are not fenced code."""
    out: list[str] = []
    buffer: list[str] = []
    fence: str | None = None
    for line in body.split("\n"):
        match = _FENCE.match(line)
        if fence is None and match:
            out.append(transform("\n".join(buffer)))
            buffer = [line]
            fence = match.group(1)
        elif fence is not None:
            buffer.append(line)
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and line.strip() == match.group(1):
                out.append("\n".join(buffer))
                buffer = []
                fence = None
        else:
            buffer.append(line)
    tail = "\n".join(buffer)
    out.append(tail if fence is not None else transform(tail))
    return "\n".join(out)


class _Linker:
    """Rewrites relative links inside one imported document."""

    def __init__(self, relpath: str, doc_paths: dict[str, str], asset_keys: dict[str, int], asset_urls: dict[int, str]):
        self.dir = posixpath.dirname(relpath)
        self.doc_paths = doc_paths      # lower-cased source relpath -> wiki path
        self.asset_keys = asset_keys    # lower-cased source relpath -> asset index
        self.asset_urls = asset_urls    # asset index -> URL or placeholder
        self.used_assets: set[int] = set()
        self.unresolved: list[str] = []

    def resolve(self, url: str) -> str | None:
        raw = url[1:-1] if url.startswith("<") and url.endswith(">") else url
        if not raw or raw.startswith(("#", "//", "?")) or re.match(r"[a-zA-Z][a-zA-Z0-9+.\-]*:", raw):
            return None
        path_part, _, fragment = raw.partition("#")
        path_part = unquote(path_part.split("?", 1)[0])
        if not path_part:
            return None
        if path_part.startswith("/"):
            if path_part.startswith(("/w/", "/files/")):
                return None  # already a wiki URL
            candidate = posixpath.normpath(path_part.lstrip("/"))  # repo-root-relative
        else:
            candidate = posixpath.normpath(posixpath.join(self.dir, path_part))
        if candidate.startswith(".."):
            self.unresolved.append(raw)
            return None
        key = candidate.lower()
        anchor = f"#{heading_slug(unquote(fragment))}" if fragment else ""
        for doc_key in (key, key + ".md", key.rstrip("/") + "/readme.md", key.rstrip("/") + "/index.md"):
            if doc_key in self.doc_paths:
                return f"/w/{self.doc_paths[doc_key]}{anchor}"
        if key in self.asset_keys:
            index = self.asset_keys[key]
            self.used_assets.add(index)
            return self.asset_urls[index]
        self.unresolved.append(raw)
        return None

    def rewrite(self, body: str) -> str:
        def inline(match: re.Match) -> str:
            new = self.resolve(match.group(2))
            return match.group(1) + (new if new is not None else match.group(2))

        def html_src(match: re.Match) -> str:
            new = self.resolve(match.group(3))
            return f"{match.group(1)}{match.group(2)}{new if new is not None else match.group(3)}{match.group(2)}"

        def img_tag(match: re.Match) -> str:
            return _SRC_ATTR.sub(html_src, match.group(0), count=1)

        def transform(text: str) -> str:
            text = _INLINE_LINK.sub(inline, text)
            text = _REFERENCE_DEF.sub(inline, text)
            return _IMG_TAG.sub(img_tag, text)

        return _outside_code(body, transform)


# --------------------------------------------------------------------------- planning


def build_plan(
    db: sqlite3.Connection,
    sources: list[Source],
    skipped: list[dict],
    *,
    parent: str = "",
    on_conflict: str = "skip",
    default_type: str | None = None,
    review_interval_days: int = 0,
) -> tuple[dict, dict[int, bytes]]:
    """Work out what an import would do. Returns (plan, blobs for the new attachments it needs)."""
    parent = normalize_path(parent) if parent.strip(" /") else ""
    on_conflict = on_conflict if on_conflict in ("skip", "update") else "skip"
    default_type = default_type if default_type in pagelib.DOC_TYPES else pagelib.DEFAULT_DOC_TYPE
    skipped = list(skipped)

    markdown = sorted((s for s in sources if _suffix(s.relpath) in MARKDOWN_EXT), key=lambda s: s.relpath.lower())
    assets = [s for s in sources if _suffix(s.relpath) not in MARKDOWN_EXT]
    if not markdown:
        raise ImportProblem("No markdown files (.md) were found in what you uploaded.")

    # Pass 1: parse every document and give it a destination.
    docs: list[dict] = []
    taken: set[str] = set()
    for source in markdown:
        text = decode(source.data).replace("\r\n", "\n").replace("\r", "\n")
        if len(text) > pagelib.MAX_BODY_CHARS + MAX_FRONT_MATTER:  # before any parsing
            skipped.append({"source": source.relpath, "reason": "document is larger than the page size limit"})
            continue
        meta, body = split_front_matter(text)
        title, body = derive_title(meta, body, source.relpath)
        if len(body) > pagelib.MAX_BODY_CHARS:
            skipped.append({"source": source.relpath, "reason": "document is larger than the page size limit"})
            continue
        try:
            path = target_path(parent, source.relpath, meta)
        except ValueError as exc:
            skipped.append({"source": source.relpath, "reason": str(exc)})
            continue
        base, n = path, 2
        while path in taken:
            path, n = f"{base}-{n}", n + 1
        taken.add(path)

        raw_type = str(meta.get("type") or meta.get("doc_type") or meta.get("category") or "").strip().lower()
        status = str(meta.get("status") or "").strip().lower()
        tags = meta.get("tags") if meta.get("tags") is not None else meta.get("keywords")
        docs.append(
            {
                "source": source.relpath,
                "path": path,
                "title": title,
                "body": body,
                "tags": parse_tags(tags),
                "has_tags": tags is not None,
                "doc_type": pagelib.match_doc_type(raw_type),
                "status": status if status in pagelib.STATUSES else None,
                "owner": str(meta.get("owner") or meta.get("author") or "").strip() or None,
                "review_interval_days": _int(meta.get("review_interval_days")),
                "last_reviewed": _timestamp(meta.get("last_reviewed")),
            }
        )

    # Pass 2: rewrite links between imported documents and to their images / attachments.
    doc_paths = {d["source"].lower(): d["path"] for d in docs}
    asset_keys = {a.relpath.lower(): i for i, a in enumerate(assets)}
    asset_urls: dict[int, str] = {}
    for i, asset in enumerate(assets):
        existing = find_existing(db, asset.relpath, asset.data)
        asset_urls[i] = existing or _PLACEHOLDER.format(i)
    used: set[int] = set()
    for doc in docs:
        linker = _Linker(doc["source"], doc_paths, asset_keys, asset_urls)
        doc["body"] = normalize_body(linker.rewrite(doc["body"]))
        used |= linker.used_assets
        doc["unresolved"] = sorted(set(linker.unresolved))[:20]

    # Pass 3: compare with what is already in the wiki.
    for doc in docs:
        existing = pagelib.get_page(db, doc["path"])
        if existing is None:
            doc["action"] = "create"
        elif on_conflict == "update":
            same = existing["title"] == doc["title"] and existing["body"] == doc["body"]
            doc["action"] = "unchanged" if same else "update"
        else:
            doc["action"] = "skip"

    plan = {
        "version": 1,
        "created_at": utcnow(),
        "options": {
            "parent": parent,
            "on_conflict": on_conflict,
            "default_type": default_type,
            "review_interval_days": int(review_interval_days or 0),
        },
        "docs": docs,
        "assets": [
            {"index": i, "relpath": assets[i].relpath, "size": len(assets[i].data)}
            for i in sorted(used)
            if asset_urls[i].startswith("socwiki-asset:")
        ],
        "unused_assets": len(assets) - len(used),
        "skipped": skipped,
    }
    blobs = {a["index"]: assets[a["index"]].data for a in plan["assets"]}
    return plan, blobs


def plan_counts(plan: dict) -> dict[str, int]:
    counts = {"create": 0, "update": 0, "skip": 0, "unchanged": 0}
    for doc in plan["docs"]:
        counts[doc["action"]] += 1
    return counts


# --------------------------------------------------------------------------- applying


def apply_plan(db: sqlite3.Connection, cfg: Config, plan: dict, read_blob, user) -> dict:
    """Carry out a plan. read_blob(index) -> bytes for each new attachment. Caller commits."""
    options = plan["options"]
    urls: dict[int, str] = {}
    problems: list[str] = []
    for asset in plan["assets"]:
        try:
            stored = store_attachment(
                db, cfg, filename=asset["relpath"], data=read_blob(asset["index"]),
                user_id=user["id"] if user is not None else None,
            )  # fmt: skip
            urls[asset["index"]] = stored["url"]
        except UploadError as exc:
            problems.append(f"{asset['relpath']}: {exc}")

    def finalize(body: str) -> str:
        return re.sub(
            r"socwiki-asset:(\d+)", lambda m: urls.get(int(m.group(1)), m.group(0)), body
        )

    result = {"created": [], "updated": [], "skipped": 0, "unchanged": 0, "problems": problems}
    for doc in plan["docs"]:
        body = finalize(doc["body"])
        owner = db.execute(
            "SELECT id FROM users WHERE username = ? COLLATE NOCASE AND is_active = 1", (doc["owner"] or "",)
        ).fetchone()
        owner_id = owner["id"] if owner else (user["id"] if user is not None else None)
        existing = pagelib.get_page(db, doc["path"])  # re-check: the wiki may have changed since the preview
        try:
            if existing is None:
                pagelib.create_page(
                    db, path=doc["path"], title=doc["title"], body=body,
                    doc_type=doc["doc_type"] or options["default_type"],
                    status=doc["status"] or "active", tags=doc["tags"], owner_id=owner_id,
                    review_interval_days=doc["review_interval_days"] or options["review_interval_days"],
                    last_reviewed_at=doc["last_reviewed"], author=user,
                    comment=f"Imported from {doc['source']}",
                )  # fmt: skip
                result["created"].append(doc["path"])
            elif options["on_conflict"] == "update":
                changed = pagelib.update_page(
                    db, existing, title=doc["title"], body=body,
                    doc_type=doc["doc_type"] or existing["doc_type"],
                    status=doc["status"] or existing["status"],
                    tags=doc["tags"] if doc["has_tags"] else pagelib.get_tags(db, existing["id"]),
                    owner_id=existing["owner_id"],
                    review_interval_days=doc["review_interval_days"] or existing["review_interval_days"],
                    author=user, comment=f"Re-imported from {doc['source']}",
                )  # fmt: skip
                if changed:
                    result["updated"].append(doc["path"])
                else:
                    result["unchanged"] += 1
            else:
                result["skipped"] += 1
        except pagelib.PageError as exc:
            problems.append(f"{doc['source']}: {exc}")

    # Links were rewritten to final paths up front, so pages imported early may have indexed
    # links to pages that did not exist yet. Refresh the link index for everything touched.
    for path in result["created"] + result["updated"]:
        page = pagelib.get_page(db, path)
        if page is not None:
            pagelib.index_page(db, page["id"])
    return result


# --------------------------------------------------------------------------- staging (web flow)

_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,40}")


def _staging_dir(cfg: Config, token: str) -> Path:
    if not _TOKEN.fullmatch(token):
        raise ImportProblem("Unknown import.")
    return cfg.tmp_dir / f"import-{token}"


def cleanup_staging(cfg: Config) -> None:
    if not cfg.tmp_dir.exists():
        return
    cutoff = time.time() - STAGING_MAX_AGE
    for entry in cfg.tmp_dir.glob("import-*"):
        try:
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass


def stage_plan(cfg: Config, plan: dict, blobs: dict[int, bytes], user_id: int) -> str:
    """Park a plan on disk between the preview and the confirmation."""
    cleanup_staging(cfg)
    token = secrets.token_urlsafe(18)
    directory = _staging_dir(cfg, token)
    directory.mkdir(parents=True)
    for index, data in blobs.items():
        (directory / f"{index}.bin").write_bytes(data)
    (directory / "plan.json").write_text(json.dumps({**plan, "user_id": user_id}), encoding="utf-8")
    return token


def load_plan(cfg: Config, token: str, user_id: int) -> dict:
    directory = _staging_dir(cfg, token)
    try:
        plan = json.loads((directory / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ImportProblem("This import has expired or was already finished. Start again.")
    if plan.get("user_id") != user_id:
        raise ImportProblem("This import belongs to someone else.")
    return plan


def staged_blob_reader(cfg: Config, token: str):
    directory = _staging_dir(cfg, token)
    return lambda index: (directory / f"{int(index)}.bin").read_bytes()


def discard_plan(cfg: Config, token: str) -> None:
    shutil.rmtree(_staging_dir(cfg, token), ignore_errors=True)

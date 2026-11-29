"""Runtime configuration, read from SOCWIKI_* environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {raw!r}")


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


DEFAULT_DOC_TYPES: tuple[tuple[str, str], ...] = (
    ("runbook", "Runbook"),
    ("playbook", "Playbook"),
    ("sop", "SOP"),
    ("kb", "KB article"),
    ("guide", "Guide"),
    ("reference", "Reference"),
)
MAX_DOC_TYPES = 16
_TYPE_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")


def parse_doc_types(raw: str) -> tuple[tuple[str, str], ...]:
    """'runbook=Runbook, kb=KB article, postmortem' -> ordered (key, label) pairs.

    Empty means the built-in set. A key without '=label' gets a label made from the key.
    The order is the order of menus and of badge colours. Raises ValueError.
    """
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_DOC_TYPES
    pairs: list[tuple[str, str]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        key, sep, label = item.partition("=")
        key = key.strip().lower()
        label = label.strip() if sep else key.replace("-", " ").capitalize()
        if not _TYPE_KEY.fullmatch(key):
            raise ValueError(
                f"{key!r} is not a valid type key: use lowercase letters, digits and dashes, up to 24 characters."
            )
        if any(key == existing for existing, _ in pairs):
            raise ValueError(f"the type {key!r} is listed twice.")
        if not label or len(label) > 40:
            raise ValueError(f"the label for {key!r} must be 1 to 40 characters.")
        pairs.append((key, label))
    if not pairs:
        raise ValueError("no document types are listed.")
    if len(pairs) > MAX_DOC_TYPES:
        raise ValueError(f"at most {MAX_DOC_TYPES} document types are supported.")
    return tuple(pairs)


@dataclass(frozen=True)
class Config:
    data_dir: Path
    site_name: str = "SOC Wiki"
    session_hours: int = 12          # idle timeout; roughly one shift
    secure_cookies: bool = False     # set when served over HTTPS (it should be)
    max_upload_mb: int = 25          # per attachment
    max_import_mb: int = 200         # per import request (zip or folder)
    proxy_hops: int = 0              # number of trusted reverse proxies in front
    doc_types: tuple[tuple[str, str], ...] = DEFAULT_DOC_TYPES
    default_doc_type: str = "kb"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "wiki.db"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    def with_overrides(self, **kwargs) -> "Config":
        return replace(self, **kwargs)


def load_config() -> Config:
    try:
        doc_types = parse_doc_types(os.environ.get("SOCWIKI_DOC_TYPES", ""))
    except ValueError as exc:
        raise SystemExit(f"SOCWIKI_DOC_TYPES: {exc}")
    keys = [key for key, _ in doc_types]
    default_type = os.environ.get("SOCWIKI_DEFAULT_DOC_TYPE", "").strip().lower()
    if default_type and default_type not in keys:
        raise SystemExit(
            f"SOCWIKI_DEFAULT_DOC_TYPE: {default_type!r} is not one of the document types ({', '.join(keys)})."
        )
    return Config(
        data_dir=Path(os.environ.get("SOCWIKI_DATA_DIR", "data")).resolve(),
        site_name=os.environ.get("SOCWIKI_SITE_NAME", "SOC Wiki").strip() or "SOC Wiki",
        session_hours=_int("SOCWIKI_SESSION_HOURS", 12),
        secure_cookies=_bool("SOCWIKI_SECURE_COOKIES", False),
        max_upload_mb=_int("SOCWIKI_MAX_UPLOAD_MB", 25),
        max_import_mb=_int("SOCWIKI_MAX_IMPORT_MB", 200),
        proxy_hops=_int("SOCWIKI_PROXY_HOPS", 0),
        doc_types=doc_types,
        default_doc_type=default_type or ("kb" if "kb" in keys else keys[0]),
    )

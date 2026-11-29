"""Small helpers shared across the app: time, slugs, paths, tags."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta, timezone

MAX_PATH_DEPTH = 8
MAX_PATH_LEN = 200
MAX_TAGS = 20


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def today() -> date:
    return datetime.now(timezone.utc).date()


def add_days(ts: str, days: int) -> str:
    """ISO timestamp + N days -> YYYY-MM-DD."""
    return (parse_ts(ts).date() + timedelta(days=days)).isoformat()


def slugify(text: str) -> str:
    """'Phishing: User-Reported Email' -> 'phishing-user-reported-email'."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:80].strip("-")


def heading_slug(text: str) -> str:
    return slugify(text) or "section"


def normalize_path(raw: str) -> str:
    """Canonical wiki path: lowercase slug segments joined by '/'. Raises ValueError."""
    segments = [slugify(s) for s in raw.replace("\\", "/").split("/")]
    segments = [s for s in segments if s]
    if not segments:
        raise ValueError("Path is empty.")
    if len(segments) > MAX_PATH_DEPTH:
        raise ValueError(f"Path is nested too deeply (max {MAX_PATH_DEPTH} levels).")
    path = "/".join(segments)
    if len(path) > MAX_PATH_LEN:
        raise ValueError(f"Path is too long (max {MAX_PATH_LEN} characters).")
    return path


def parent_path(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


_ACRONYMS = {
    "kb": "KB", "kbs": "KBs", "sop": "SOP", "sops": "SOPs", "ir": "IR", "soc": "SOC", "siem": "SIEM",
    "edr": "EDR", "xdr": "XDR", "soar": "SOAR", "dlp": "DLP", "iam": "IAM", "mfa": "MFA", "vpn": "VPN",
    "dns": "DNS", "faq": "FAQ", "faqs": "FAQs", "ioc": "IOC", "iocs": "IOCs", "phi": "PHI", "ehr": "EHR",
    "it": "IT", "ot": "OT", "api": "API", "aws": "AWS", "ad": "AD", "pki": "PKI", "waf": "WAF",
}  # fmt: skip


def humanize(segment: str) -> str:
    """'incident-response' -> 'Incident response'; 'kb' -> 'KB'."""
    words = [_ACRONYMS.get(w, w) for w in segment.replace("-", " ").split()]
    if not words:
        return segment
    words[0] = words[0][:1].upper() + words[0][1:]
    return " ".join(words)


def parse_tags(raw) -> list[str]:
    """Accepts 'phishing, tool:splunk, MITRE:T1566' or a list; returns clean unique tags."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else re.split(r"[,\n;]", str(raw))
    tags: list[str] = []
    for item in items:
        tag = re.sub(r"\s+", "-", str(item).strip().lower().lstrip("#"))
        tag = re.sub(r"[^a-z0-9:._+-]", "", tag).strip("-.:")[:40]
        if tag and tag not in tags:
            tags.append(tag)
    return tags[:MAX_TAGS]


def clean_text(value: str | None, limit: int) -> str:
    """Single-line, trimmed, control characters removed."""
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value or "")
    return re.sub(r"\s+", " ", value).strip()[:limit]


def normalize_body(body: str | None) -> str:
    body = (body or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    body = re.sub(r"\A(?:[ \t]*\n)+", "", body).rstrip()  # no blank lines at either end
    return body + "\n" if body else ""

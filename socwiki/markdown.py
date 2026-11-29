"""Markdown -> safe HTML.

Pipeline: markdown-it (GitHub-flavoured: tables, task lists, alerts, footnotes,
autolinks) + [[wiki links]] + Pygments highlighting, then everything goes through
an allow-list HTML sanitizer. Raw HTML in pages is permitted (people paste
<details>, <kbd>, <br> ...) but only what the allow-list lets through survives,
so page content can never run script or restyle the app.
"""

from __future__ import annotations

import html
import re
import threading
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urljoin, urlsplit

import nh3
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token
from mdit_py_plugins.anchors import anchors_plugin
from mdit_py_plugins.deflist import deflist_plugin
from mdit_py_plugins.gfm import gfm_plugin
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexer import RegexLexer, default
from pygments.lexers import get_lexer_by_name
from pygments.token import (
    STANDARD_TYPES,
    Comment,
    Keyword,
    Name,
    Number,
    Operator,
    Punctuation,
    String,
    Text,
    Whitespace,
)
from pygments.util import ClassNotFound

from .util import heading_slug, normalize_path

# (target) -> (href, exists, default_label)
WikiLinkResolver = Callable[[str], tuple[str, bool, str]]

MAX_HIGHLIGHT_CHARS = 5_000      # per code block; longer blocks are shown as plain text
MAX_HIGHLIGHT_TOTAL = 25_000     # per rendered page
HIGHLIGHT_CACHE_SIZE = 256
MAX_WIKILINK_CHARS = 512
MAX_BARE_URL_CHARS = 2_000


@dataclass
class TocItem:
    level: int
    text: str
    anchor: str


@dataclass
class Rendered:
    html: str
    toc: list[TocItem] = field(default_factory=list)
    links: set[str] = field(default_factory=set)  # internal wiki paths this text links to


# --------------------------------------------------------------------------- highlighting


class SplLexer(RegexLexer):
    """Minimal Splunk SPL lexer (Pygments ships none): enough to make searches readable."""

    name = "Splunk SPL"
    aliases = ["spl", "splunk"]
    flags = re.IGNORECASE | re.MULTILINE

    tokens = {
        "root": [
            (r"\s+", Whitespace),
            (r'"(\\.|[^"\\])*"', String.Double),
            (r"'(\\.|[^'\\])*'", String.Single),
            (r"\|", Punctuation, "command"),
            (r"\b(AND|OR|NOT|BY|AS|IN|OVER|OUTPUT|OUTPUTNEW|WHERE|LIKE)\b", Keyword),
            (r"\b(true|false|null)\b", Keyword.Constant),
            (r"-?\b\d+(\.\d+)?(ms|[smhdw]|mon|y)?\b(?![\w.])", Number),
            (r"[\w.:]+(?=\()", Name.Function),
            (r"[\w.:{}@][\w.:{}@-]*(?=\s*(=|!=|<=?|>=?))", Name.Attribute),
            (r"!=|<=|>=|==|[=<>+*/%]|-+", Operator),  # a run of dashes in one token: linear, not quadratic
            (r"[()\[\],]", Punctuation),
            (r"[\w.:*@$?{}/\\~-]+", Name),
            (r".", Text),
        ],
        "command": [
            (r"\s+", Whitespace),
            (r"[a-z_]\w*", Name.Builtin, "#pop"),
            default("#pop"),
        ],
    }


# Only these languages are highlighted; anything else is shown as plain text. Several
# Pygments lexers backtrack catastrophically on crafted input (a quote followed by a few
# dozen backslashes can take hours), so the list holds lexers checked against hostile
# input in tests/test_security.py. Add a language only together with that check.
_HIGHLIGHT_LANGUAGES = {
    "bash": "bash", "sh": "bash", "shell": "bash", "zsh": "bash", "console": "console",
    "powershell": "powershell", "ps1": "powershell", "pwsh": "powershell",
    "batch": "batch", "bat": "batch", "cmd": "batch",
    "python": "python", "py": "python",
    "javascript": "javascript", "js": "javascript", "typescript": "typescript", "ts": "typescript",
    "json": "json", "yaml": "yaml", "yml": "yaml", "sigma": "yaml", "toml": "toml", "ini": "ini",
    "xml": "xml", "html": "html", "sql": "sql", "kql": "kql", "kusto": "kql",
    "yara": "yara", "go": "go", "rust": "rust", "vbscript": "vbscript", "vbs": "vbscript",
    "http": "http", "diff": "diff", "patch": "diff", "dockerfile": "dockerfile", "nginx": "nginx",
    "markdown": "markdown", "md": "markdown",
}  # fmt: skip
HIGHLIGHT_LANGUAGES = sorted(set(_HIGHLIGHT_LANGUAGES.values()) | {"spl"})
_FORMATTER = HtmlFormatter(nowrap=True)

# Highlighting cost is bounded per page, and results are cached so that page views and
# live previews do not redo the work for code that has not changed.
_highlight_budget: ContextVar[int] = ContextVar("highlight_budget", default=MAX_HIGHLIGHT_TOTAL)
_highlight_cache: OrderedDict[tuple[str, str], str] = OrderedDict()
_highlight_lock = threading.Lock()


def _get_lexer(label: str):
    if label in ("spl", "splunk"):
        return SplLexer(stripnl=False)
    name = _HIGHLIGHT_LANGUAGES.get(label)
    if name is None:
        return None
    try:
        return get_lexer_by_name(name, stripnl=False)
    except ClassNotFound:
        return None


def _highlight(code: str, lang: str, _attrs: str) -> str:
    label = re.sub(r"[^a-z0-9+#._-]", "", (lang or "").strip().lower())[:20]
    key = (label, code)
    with _highlight_lock:
        body = _highlight_cache.get(key)
        if body is not None:
            _highlight_cache.move_to_end(key)
    if body is None:
        body = html.escape(code, quote=False)
        budget = _highlight_budget.get()
        lexer = _get_lexer(label) if len(code) <= min(MAX_HIGHLIGHT_CHARS, budget) else None
        if lexer is not None:
            _highlight_budget.set(budget - len(code))
            try:
                body = pygments_highlight(code, lexer, _FORMATTER)
            except Exception:  # a lexer bug must never break page rendering
                pass
            else:
                with _highlight_lock:
                    _highlight_cache[key] = body
                    while len(_highlight_cache) > HIGHLIGHT_CACHE_SIZE:
                        _highlight_cache.popitem(last=False)
    lang_attr = f' data-lang="{label}"' if label else ""
    # markdown-it uses the string as-is when it starts with "<pre".
    return f'<pre class="highlight"{lang_attr}><code>{body}</code></pre>'


# --------------------------------------------------------------------------- [[wiki links]]


def _wikilink_rule(state: StateInline, silent: bool) -> bool:
    src, pos = state.src, state.pos
    if not src.startswith("[[", pos):
        return False
    # Bounded search: an unclosed "[[" must not scan the rest of the page (quadratic on "[[[[…").
    end = src.find("]]", pos + 2, min(state.posMax, pos + 2 + MAX_WIKILINK_CHARS))
    if end == -1:
        return False
    inner = src[pos + 2 : end]
    if not inner.strip() or "\n" in inner or "[" in inner or "]" in inner:
        return False
    if not silent:
        target, _, label = inner.partition("|")
        token = state.push("wikilink", "a", 0)
        token.meta = {"target": target.strip(), "label": label.strip()}
    state.pos = end + 2
    return True


def _render_wikilink(self, tokens, idx, options, env) -> str:
    meta = tokens[idx].meta
    target, label = meta["target"], meta["label"]
    resolver: WikiLinkResolver | None = env.get("resolve_wikilink")
    if resolver is None:
        return escapeHtml(label or target)
    href, exists, default_label = resolver(target)
    text = label or default_label or target
    if exists:
        return f'<a class="wikilink" href="{escapeHtml(href)}">{escapeHtml(text)}</a>'
    return (
        f'<a class="wikilink wikilink-new" href="{escapeHtml(href)}" '
        f'title="This page does not exist yet. Click to create it.">{escapeHtml(text)}</a>'
    )


# --------------------------------------------------------------------------- core tweaks


def _table_align_rule(state: StateCore) -> None:
    """markdown-it aligns table cells with inline styles; our CSP forbids those. Use classes."""
    for token in state.tokens:
        if token.type in ("th_open", "td_open") and token.attrs and "style" in token.attrs:
            match = re.search(r"text-align:\s*(left|right|center)", str(token.attrs.pop("style")))
            if match:
                token.attrJoin("class", f"align-{match.group(1)}")


_BARE_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"'`]{1,%d}" % MAX_BARE_URL_CHARS, re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,:;!?'\"*_~"


def _trim_url(url: str) -> str:
    """Drop trailing punctuation the way GFM does: 'see https://x.test/a).' links 'https://x.test/a'."""
    while url:
        last = url[-1]
        if last in _TRAILING_PUNCTUATION or (last == ")" and url.count(")") > url.count("(")):
            url = url[:-1]
        else:
            break
    return url


def _linkify_text(token: Token) -> list[Token]:
    text, pieces, last = token.content, [], 0
    for match in _BARE_URL.finditer(text):
        start = match.start()
        if start < last or (start > 0 and (text[start - 1].isalnum() or text[start - 1] in "@/:.-_")):
            continue
        url = _trim_url(match.group(0))
        prefix = 8 if url[:8].lower() == "https://" else 7 if url[:7].lower() == "http://" else 4
        if len(url) <= prefix:  # a bare "https://" or "www." links nothing
            continue
        if start > last:
            pieces.append(_text_token(text[last:start]))
        href = url if "://" in url[:8] else "http://" + url
        link_open = Token("link_open", "a", 1, attrs={"href": href}, markup="linkify", info="auto")
        link_close = Token("link_close", "a", -1, markup="linkify", info="auto")
        pieces += [link_open, _text_token(url), link_close]
        last = start + len(url)
    if not pieces:
        return [token]
    if last < len(text):
        pieces.append(_text_token(text[last:]))
    return pieces


def _text_token(content: str) -> Token:
    return Token("text", "", 0, content=content)


def _bare_links_rule(state: StateCore) -> None:
    """Link bare https://… and www.… addresses in text, outside links and code. Linear time."""
    for block in state.tokens:
        if block.type != "inline" or not block.children:
            continue
        children: list[Token] = []
        depth = 0
        for token in block.children:
            if token.type == "link_open":
                depth += 1
            elif token.type == "link_close":
                depth -= 1
            lowered = token.content.lower() if token.type == "text" else ""
            if depth == 0 and ("http" in lowered or "www." in lowered):
                children.extend(_linkify_text(token))
            else:
                children.append(token)
        block.children = children


def _build_parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": True, "highlight": _highlight})
    gfm_plugin(md, front_matter=True, tasklists_editable=True)
    # GFM's bare-URL autolink rules are quadratic on crafted input; a linear rule replaces them.
    md.disable(["gfm_autolink_www", "gfm_autolink_protocol", "gfm_autolink_email"])
    deflist_plugin(md)
    anchors_plugin(md, min_level=1, max_level=4, slug_func=heading_slug, permalink=True, permalinkSymbol="#")
    md.inline.ruler.before("link", "wikilink", _wikilink_rule)
    md.add_render_rule("wikilink", _render_wikilink)
    md.add_render_rule("front_matter", lambda *args, **kwargs: "")
    md.core.ruler.push("table_align", _table_align_rule)
    md.core.ruler.after("text_join", "bare_links", _bare_links_rule)
    return md


_MD = _build_parser()

# --------------------------------------------------------------------------- sanitizer

_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

_TAGS = _HEADINGS | {
    "a", "abbr", "b", "blockquote", "br", "caption", "code", "col", "colgroup", "dd", "del",
    "details", "div", "dl", "dt", "em", "figcaption", "figure", "hr", "i", "img", "input",
    "ins", "kbd", "li", "mark", "ol", "p", "pre", "q", "s", "samp", "section", "small", "span",
    "strong", "sub", "summary", "sup", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "u", "ul", "var",
}  # fmt: skip

_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href", "title", "id"},
    "abbr": {"title"},
    "col": {"span"},
    "details": {"open"},
    "img": {"src", "alt", "title", "width", "height"},
    "input": {"checked"},  # type is forced to "checkbox" below
    "li": {"id"},
    "ol": {"start"},
    "pre": {"data-lang"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    **{h: {"id"} for h in _HEADINGS},
}

_ALIGN = {"align-left", "align-right", "align-center"}
_ALLOWED_CLASSES: dict[str, set[str]] = {
    "a": {"wikilink", "wikilink-new", "header-anchor", "footnote-backref"},
    "div": {"markdown-alert"} | {f"markdown-alert-{k}" for k in ("note", "tip", "important", "warning", "caution")},
    "p": {"markdown-alert-title"},
    "pre": {"highlight"},
    "span": {cls for cls in STANDARD_TYPES.values() if cls},
    "ul": {"contains-task-list"},
    "ol": {"contains-task-list", "footnotes-list"},
    "li": {"task-list-item", "footnote-item"},
    "input": {"task-list-item-checkbox"},
    "sup": {"footnote-ref"},
    "hr": {"footnotes-sep"},
    "section": {"footnotes"},
    "td": _ALIGN,
    "th": _ALIGN,
}

_CLEANER = nh3.Cleaner(
    tags=_TAGS,
    clean_content_tags={
        "script", "style", "iframe", "object", "embed", "noscript", "template", "title",
        "textarea", "select", "option", "svg", "math",
    },  # fmt: skip
    attributes=_ATTRIBUTES,
    allowed_classes=_ALLOWED_CLASSES,
    # Any <input> that survives is a checkbox (task lists); never a text or password field.
    set_tag_attribute_values={"input": {"type": "checkbox"}},
    url_schemes={"http", "https", "mailto"},
    link_rel="noopener noreferrer",
    strip_comments=True,
)


def sanitize(raw_html: str) -> str:
    return _CLEANER.clean(raw_html)


# --------------------------------------------------------------------------- public API


def _toc(tokens) -> list[TocItem]:
    items: list[TocItem] = []
    for i, token in enumerate(tokens):
        if token.type != "heading_open" or token.tag not in ("h1", "h2", "h3"):
            continue
        anchor = token.attrGet("id")
        if not anchor or i + 1 >= len(tokens):
            continue
        parts: list[str] = []
        for child in tokens[i + 1].children or []:
            if child.type == "link_open" and child.attrGet("class") == "header-anchor":
                break
            if child.type in ("text", "code_inline"):
                parts.append(child.content)
            elif child.type == "wikilink":
                parts.append(child.meta["label"] or child.meta["target"])
        text = "".join(parts).strip()
        if text:
            items.append(TocItem(level=int(token.tag[1]), text=text, anchor=str(anchor)))
    return items


def _internal_links(tokens, current_path: str | None) -> set[str]:
    """Wiki paths targeted by ordinary markdown links like [x](/w/some/page) or [x](sibling)."""
    found: set[str] = set()
    base = f"/w/{current_path}" if current_path else "/w/"
    for token in tokens:
        for child in token.children or []:
            if child.type != "link_open":
                continue
            href = str(child.attrGet("href") or "")
            if not href or href.startswith(("#", "?")) or child.attrGet("class") == "header-anchor":
                continue
            parts = urlsplit(href)
            if parts.scheme or parts.netloc:
                continue
            resolved = urlsplit(urljoin(base, href)).path
            if resolved.startswith("/w/"):
                try:
                    found.add(normalize_path(resolved[3:]))
                except ValueError:
                    pass
    return found


def render(
    text: str,
    *,
    resolve_wikilink: WikiLinkResolver | None = None,
    current_path: str | None = None,
) -> Rendered:
    """Render markdown to sanitized HTML, plus its table of contents and internal links."""
    env: dict = {"resolve_wikilink": resolve_wikilink}
    budget = _highlight_budget.set(MAX_HIGHLIGHT_TOTAL)
    try:
        tokens = _MD.parse(text or "", env)
        raw = _MD.renderer.render(tokens, _MD.options, env)
    finally:
        _highlight_budget.reset(budget)
    return Rendered(html=sanitize(raw), toc=_toc(tokens), links=_internal_links(tokens, current_path))


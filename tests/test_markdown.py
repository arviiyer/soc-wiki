import pytest

from socwiki.markdown import render, sanitize
from socwiki.util import humanize, normalize_path, parse_tags, slugify


def html(text, **kwargs):
    return render(text, **kwargs).html


@pytest.mark.parametrize(
    "payload",
    [
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        '<a href="javascript:alert(1)">x</a>',
        "[x](javascript:alert(1))",
        '<iframe src="https://evil.example"></iframe>',
        "<svg onload=alert(1)><script>alert(1)</script></svg>",
        '<div style="position:fixed;inset:0">overlay</div>',
        '<object data="x"></object><embed src="x">',
        "<math><mtext><script>alert(1)</script></mtext></math>",
        '<a href="data:text/html,<script>alert(1)</script>">x</a>',
        "<details ontoggle=alert(1) open>x</details>",
        "<style>body{display:none}</style>",
        '<base href="https://evil.example/">',
        '<meta http-equiv="refresh" content="0;url=https://evil.example">',
    ],
)
def test_active_content_never_survives(payload):
    out = html(payload).lower()
    # A refused URL may remain as inert text ("[x](javascript:...)"); it must never be an attribute.
    for needle in (
        "<script", "onerror", "onload", "ontoggle", 'href="javascript', "<iframe", "<object", "<embed",
        "style=", "<style", "<base", "<meta", 'href="data:',
    ):  # fmt: skip
        assert needle not in out


def test_forms_cannot_be_built_from_page_content():
    out = html('<form action="https://evil.example"><input type="password" name="pw"><button>Sign in</button></form>')
    assert "<form" not in out and "<button" not in out and "password" not in out
    assert 'type="checkbox"' in out  # any surviving input is forced to be a checkbox


def test_page_content_cannot_borrow_app_css_classes():
    out = html('<div class="topbar flash-error">x</div>\n\n<span class="k btn">y</span>')
    assert "topbar" not in out and "btn" not in out
    assert 'class="k"' in out  # syntax-highlighting classes are the only ones allowed on spans


def test_image_urls_keep_only_http_schemes():
    assert 'src="https://example.com/a.png"' in html("![a](https://example.com/a.png)")
    assert "<img" not in html("![a](data:image/svg+xml;base64,AAAA)")
    assert 'src="data:' not in html('<img src="data:image/svg+xml;base64,AAAA">')


def test_gfm_features_render():
    out = html(
        "## Step 1: Triage & scope\n\n- [ ] one\n- [x] two\n\n| a | b |\n|:--|--:|\n| 1 | 2 |\n\n"
        "> [!WARNING]\n> careful\n\n~~old~~ www.example.com\n\n```kql\nT | where x == 1\n```\n"
    )
    assert '<h2 id="step-1-triage-scope">' in out
    assert 'class="task-list-item-checkbox"' in out and "checked" in out
    assert 'class="align-right"' in out and "style=" not in out
    assert "markdown-alert-warning" in out
    assert "<s>old</s>" in out and 'href="http://www.example.com"' in out
    assert '<pre class="highlight" data-lang="kql">' in out and '<span class="k">where</span>' in out


def test_spl_is_highlighted_and_unknown_languages_are_escaped():
    assert '<span class="nb">stats</span>' in html("```spl\nindex=main | stats count by user\n```")
    assert "&lt;b&gt;" in html("```nosuchlang\n<b>x</b>\n```")


def test_front_matter_and_html_comments_are_hidden():
    out = html("---\ntitle: x\n---\n\n<!-- guidance for authors -->\n\nBody")
    assert "title: x" not in out and "guidance" not in out and "Body" in out


def test_wikilinks_use_the_resolver():
    def resolver(target):
        return ("/w/found", True, "Found Title") if target == "There" else ("/new?path=nope", False, "Nope")

    out = html("[[There]] [[There|custom]] [[Nope]] `[[code]]`", resolve_wikilink=resolver)
    assert '<a class="wikilink" href="/w/found"' in out and ">Found Title</a>" in out and ">custom</a>" in out
    assert 'class="wikilink wikilink-new" href="/new?path=nope"' in out
    assert "<code>[[code]]</code>" in out


def test_wikilink_labels_are_escaped():
    out = html("[[x|<img src=x onerror=alert(1)>]]", resolve_wikilink=lambda t: ("/w/x", True, "X"))
    assert "<img" not in out


def test_toc_and_internal_links():
    rendered = render(
        "# One\n\n## Two `code`\n\n### Three\n\n#### Four\n\n[a](/w/kb/thing#x) [b](../other) [c](https://x.test/w/no)",
        current_path="runbooks/phishing/page",
    )
    assert [(i.level, i.text, i.anchor) for i in rendered.toc] == [
        (1, "One", "one"), (2, "Two code", "two-code"), (3, "Three", "three"),
    ]  # fmt: skip
    assert rendered.links == {"kb/thing", "runbooks/other"}


def test_sanitizing_rendered_output_again_changes_nothing():
    once = html("# T\n\n- [ ] a\n\n```python\nprint(1)\n```\n")
    assert sanitize(once) == once


def test_slugs_and_paths():
    assert slugify("Phishing: User-Reported Email!") == "phishing-user-reported-email"
    assert slugify("Résumé T1566.001") == "resume-t1566-001"
    assert normalize_path("/Runbooks//Phishing Triage/") == "runbooks/phishing-triage"
    assert normalize_path("a\\b/../c") == "a/b/c"  # no traversal: '..' simply disappears
    for bad in ("", "///", "!!!", "/".join("abcdefghi")):
        with pytest.raises(ValueError):
            normalize_path(bad)


def test_tags_and_labels():
    assert parse_tags("Phishing, tool:Splunk; #MITRE:T1566, phishing, two words") == [
        "phishing", "tool:splunk", "mitre:t1566", "two-words",
    ]  # fmt: skip
    assert parse_tags(["a", "<script>"]) == ["a", "script"]
    assert humanize("incident-response") == "Incident response"
    assert humanize("kb") == "KB" and humanize("edr-sops") == "EDR SOPs"

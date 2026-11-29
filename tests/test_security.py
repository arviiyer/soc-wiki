"""Regression tests for the issues found in the pre-release security review."""

import hashlib
import io
import os
import secrets
import time
import zipfile

import pytest

from conftest import PASSWORD, Session, csrf_of
from socwiki import importer, pages
from socwiki.auth import MAX_LOGIN_FAILURES
from socwiki.files import blob_path
from socwiki.markdown import HIGHLIGHT_LANGUAGES, render

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def seconds(fn, *args, **kwargs) -> float:
    started = time.perf_counter()
    fn(*args, **kwargs)
    return time.perf_counter() - started


def text(response) -> str:
    return response.get_data(as_text=True)


# --------------------------------------------------------------------------- request size


def test_signed_out_visitors_cannot_send_large_form_bodies(anonymous):
    body = "a&" * 50_000  # 100 KB of empty fields: cheap to send, tens of times its size to parse
    response = anonymous.client.post("/login", data=body, content_type="application/x-www-form-urlencoded")
    assert response.status_code == 413


def test_large_page_saves_must_be_multipart(as_editor):
    fields = {"path": "kb/big", "title": "Big", "body": "x" * 200_000}
    assert as_editor.post("/new", fields).status_code == 413  # urlencoded: the small-form cap
    assert as_editor.post("/new", fields, content_type="multipart/form-data").status_code == 303


# --------------------------------------------------------------------------- highlighting

N = 1500
HOSTILE_CODE = [
    "a" * N, " " * N + "x", "\t" * N + "x", "\n" * N + "x", "1" * N + "x", "." * N, "-" * N, "/" * N, "\\" * N,
    '"' + "\\" * N, "'" + "a" * N, "<" * N, "(" * N, "[" * N, "{" * N, "#" * N, "$" * N, "a " * (N // 2) + "(",
    "a." * (N // 2) + "(", "a-" * (N // 2), "1." * (N // 2) + "x", "/*" * (N // 2), "<!--" + " " * N,
    "a" + " " * N + "=", "a:" * (N // 2), "@a" * (N // 2), "%" * N, " a" * (N // 2) + "\\",
    '"' + "\\" * 60, "'" + "\\" * 60, "`" + "\\" * 60, "<<EOF\n" + "a\n" * (N // 2), '"' + '\\"' * (N // 2),
]


@pytest.mark.parametrize("language", HIGHLIGHT_LANGUAGES)
def test_highlighted_languages_stay_fast_on_hostile_input(language):
    for code in HOSTILE_CODE:
        took = seconds(render, f"```{language}\n{code}\n```\n")
        assert took < 1.0, f"{language} took {took:.2f}s on {code[:12]!r}…"


@pytest.mark.parametrize("language", ["scala", "registry", "zeek", "fish", "rego", "c", "nosuchlanguage"])
def test_other_languages_are_shown_as_plain_text(language):
    page = f"```{language}\n\"" + "\\" * 60 + "\n```\n"
    assert seconds(render, page) < 0.5
    assert "<span" not in render(page).html


def test_highlighting_work_is_bounded_per_page():
    tag = secrets.token_hex(4)  # unique code, so earlier tests' cached blocks don't count
    block = "x = 1\n" * 800
    page = "".join(f"```python\n# {tag} block {i}\n{block}```\n\n" for i in range(8))
    highlighted = render(page).html.count('data-lang="python"><code><span')
    assert highlighted == 5  # about 4,800 characters each against a 25,000-character budget


# --------------------------------------------------------------------------- rendering stays linear


@pytest.mark.parametrize("unit", ["[", "[[", "<http://a", "www.a", "https://", "[[x"])
def test_rendering_stays_linear(unit):
    # Compare growth rather than absolute time, so the test means the same on slow CI machines:
    # four times the input should take about four times as long, not sixteen.
    count = 50_000 // len(unit)
    small = min(seconds(render, unit * count) for _ in range(2))
    large = seconds(render, unit * count * 4)
    assert large < 8 * small + 0.05, f"{unit!r}: {small:.2f}s -> {large:.2f}s for 4x the input"


def test_bare_links_still_work():
    html = render("See www.example.com, https://x.test/a?b=1). Not `https://code.test` or [x](https://y.test).").html
    assert '<a href="http://www.example.com"' in html and ">www.example.com</a>," in html
    assert '<a href="https://x.test/a?b=1"' in html and "</a>)." in html
    assert "<code>https://code.test</code>" in html and html.count("<a ") == 3


# --------------------------------------------------------------------------- import parsing


def test_title_detection_is_fast_and_correct():
    assert seconds(importer.derive_title, {}, "# a" + " " * 20_000 + "x\n", "doc.md") < 0.2
    assert seconds(importer.derive_title, {}, "a" * 20_000 + "\n" + "=" * 20_000 + "\n", "doc.md") < 0.2
    assert importer.derive_title({}, "# Triage ##\n\nBody", "x.md") == ("Triage", "\nBody")
    assert importer.derive_title({}, "# C#\nBody", "x.md") == ("C#", "Body")
    assert importer.derive_title({}, "\n\nIntro text\n=====\nBody", "x.md") == ("Intro text", "Body")
    assert importer.derive_title({}, "## Second level\nBody", "my_notes.md")[0] == "My notes"
    assert importer.derive_title({}, "#NoSpace\nBody", "x.md")[0] == "X"


@pytest.mark.parametrize("unit", ["<img ", "<img src=", "<img src='", "<img " + "a" * 50])
def test_image_rewriting_is_linear(unit):
    linker = importer._Linker("doc.md", {}, {}, {})
    count = 20_000
    small = min(seconds(linker.rewrite, unit * count) for _ in range(2))
    large = seconds(linker.rewrite, unit * count * 4)
    assert large < 8 * small + 0.05, f"{unit!r}: {small:.3f}s -> {large:.3f}s for 4x the input"


def test_front_matter_aliases_are_rejected_quickly():
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    lines += [f"a{i}: &a{i} [" + ", ".join([f"*a{i - 1}"] * 9) + "]" for i in range(1, 12)]
    text_ = "---\n" + "\n".join(lines) + "\ntitle: *a11\n---\n# Real title\n"

    def parse():
        meta, body = importer.split_front_matter(text_)
        return importer.derive_title(meta, body, "bomb.md")

    assert seconds(parse) < 0.5
    assert importer.split_front_matter(text_)[0] == {}


def test_front_matter_keeps_only_scalars():
    meta, _ = importer.split_front_matter("---\ntitle: Ok\ntags: [a, [b, c], {d: e}, 7]\nowner: {name: x}\n---\nBody")
    assert meta == {"title": "Ok", "tags": ["a", 7], "owner": None}


def test_oversized_zip_directories_are_refused_before_parsing(monkeypatch):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for i in range(40):
            archive.writestr(f"empty-{i}.txt", b"")
    monkeypatch.setattr(importer, "MAX_ZIP_DIRECTORY_BYTES", 500)
    with pytest.raises(importer.ImportProblem, match="too many files"):
        importer.sources_from_uploads([("many.zip", buffer.getvalue())], max_total=10**6)
    monkeypatch.setattr(importer, "MAX_ZIP_DIRECTORY_BYTES", 10**6)
    monkeypatch.setattr(importer, "MAX_ZIP_ENTRIES", 10)
    with pytest.raises(importer.ImportProblem, match="more than 10 entries"):
        importer.sources_from_uploads([("many.zip", buffer.getvalue())], max_total=10**6)


def test_folder_import_skips_symbolic_links(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    (root / "real.md").write_text("# Real\n")
    (tmp_path / "outside.md").write_text("# Secret\n")
    os.symlink(tmp_path / "outside.md", root / "link.md")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x.md").write_text("# X\n")
    os.symlink(tmp_path / "elsewhere", root / "linked-dir")
    sources, skipped = importer.sources_from_path(root, max_total=10**6)
    assert [s.relpath for s in sources] == ["real.md"]
    assert {"source": "link.md", "reason": "symbolic link (not followed)"} in skipped


# --------------------------------------------------------------------------- templates


def test_template_descriptions_are_read_without_a_regex(db, users):
    pages.create_page(db, path="templates/hostile", title="Hostile", body="<!--" + " " * 50_000 + "x", author=users["erin"])
    pages.create_page(db, path="templates/fine", title="Fine", body="<!-- Use this for X. -->\n\nBody", author=users["erin"])
    started = time.perf_counter()
    found = {t["path"]: t["description"] for t in pages.list_templates(db)}
    assert time.perf_counter() - started < 0.5
    assert found["templates/fine"] == "Use this for X." and found["templates/hostile"] == ""


# --------------------------------------------------------------------------- accounts


def test_failed_sign_ins_from_one_address_do_not_lock_out_another(app, users):
    attacker = Session(app)
    attacker.client.environ_base["REMOTE_ADDR"] = "10.9.9.9"
    for _ in range(MAX_LOGIN_FAILURES):
        attacker.post("/login", {"username": "admin", "password": "wrong"})
    assert "Too many failed" in text(attacker.post("/login", {"username": "admin", "password": PASSWORD}))
    Session(app, "admin")  # the real admin, from their own machine, still signs in (asserts a 303)


def test_display_names_cannot_pass_for_another_account(as_editor):
    for taken in ("VIC", "admin"):  # another account's display name, another account's username
        response = as_editor.post("/account", {"action": "profile", "display_name": taken})
        assert response.status_code == 400 and "Another account already uses that name" in text(response)
    assert as_editor.post("/account", {"action": "profile", "display_name": "Erin Smith"}).status_code == 303


def test_history_and_recent_changes_show_usernames(as_editor):
    as_editor.post("/new", {"path": "kb/who", "title": "Who", "body": "x"})
    assert "@erin" in text(as_editor.get("/history/kb/who")) and "@erin" in text(as_editor.get("/recent"))


def test_password_change_guesses_are_throttled(as_editor):
    attempt = {"action": "password", "new_password": PASSWORD + "!", "confirm": PASSWORD + "!"}
    for _ in range(MAX_LOGIN_FAILURES):
        assert "not correct" in text(as_editor.post("/account", {**attempt, "current_password": "nope"}))
    blocked = as_editor.post("/account", {**attempt, "current_password": PASSWORD})
    assert "Too many incorrect attempts" in text(blocked)


def test_sessions_end_after_a_week_however_active(as_editor, db):
    db.execute("UPDATE sessions SET created_at = '2020-01-01T00:00:00Z'")
    db.commit()
    assert as_editor.get("/w/home").status_code == 303


def test_non_ascii_tokens_get_a_400_not_a_500(as_editor, app, setup_token):
    assert as_editor.post("/new", {"path": "kb/x", "title": "x", "body": "x", "csrf_token": "é"}).status_code == 400


def test_non_ascii_setup_token_gets_a_400(app, setup_token):
    client = app.test_client()
    token = csrf_of(client.get("/setup"))
    form = {"csrf_token": token, "setup_token": "é", "display_name": "A", "username": "ada",
            "password": PASSWORD, "confirm": PASSWORD}  # fmt: skip
    assert client.post("/setup", data=form).status_code == 400


# --------------------------------------------------------------------------- attachments


def upload(session, name, data):
    response = session.post("/api/upload", {"file": (io.BytesIO(data), name)}, content_type="multipart/form-data")
    return response.get_json()["url"]


def test_purging_a_page_removes_files_only_it_used(as_editor, as_admin, db, app):
    secret = upload(as_editor, "secret.png", PNG)
    shared = upload(as_editor, "shared.png", PNG + b"shared")
    as_editor.post("/new", {"path": "ir/case", "title": "Case", "body": f"![s]({secret}) ![x]({shared})"})
    as_editor.post("/new", {"path": "ir/other", "title": "Other", "body": f"![x]({shared})"})
    as_editor.post("/delete/ir/case")
    page_id = db.execute("SELECT id FROM pages WHERE path = 'ir/case'").fetchone()["id"]
    as_admin.post(f"/admin/trash/{page_id}", {"action": "purge"})

    assert as_editor.get(secret).status_code == 404
    assert not blob_path(app.config["SOCWIKI"], hashlib.sha256(PNG).hexdigest()).exists()
    assert as_editor.get(shared).status_code == 200  # still used by another page


def test_files_need_their_real_name_and_are_not_cached(as_editor):
    url = upload(as_editor, "evidence.png", PNG)
    served = as_editor.get(url)
    assert served.status_code == 200 and served.headers["Cache-Control"] == "no-store"
    assert as_editor.get(url.replace("evidence.png", "anything.png")).status_code == 404

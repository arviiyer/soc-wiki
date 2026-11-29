import io
import re
import zipfile

import pytest

from conftest import PASSWORD, Session, csrf_of
from socwiki import pages
from socwiki.auth import MAX_LOGIN_FAILURES

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def text(response) -> str:
    return response.get_data(as_text=True)


def new_page(session, path="kb/first", title="First", body="Hello **world**", **extra):
    return session.post("/new", {"path": path, "title": title, "body": body, "doc_type": "kb", **extra})


# --------------------------------------------------------------------------- first run & sign-in


def test_first_run_requires_the_server_side_setup_token(app, setup_token):
    client = app.test_client()
    assert client.get("/").headers["Location"].endswith("/setup")
    token = csrf_of(client.get("/setup"))
    form = {"csrf_token": token, "display_name": "Ada", "username": "ada", "password": PASSWORD, "confirm": PASSWORD}
    assert client.post("/setup", data={**form, "setup_token": "guess"}).status_code == 400
    assert client.post("/setup", data={**form, "setup_token": setup_token, "password": "short", "confirm": "short"}).status_code == 400
    assert client.post("/setup", data={**form, "setup_token": setup_token}).status_code == 303
    assert "Ada" in text(client.get("/"))
    # Setup is closed for good once an account exists.
    assert app.test_client().get("/setup").headers["Location"].endswith("/login")


def test_everything_requires_sign_in(anonymous):
    for url in ("/", "/w/home", "/search?q=x", "/raw/home", "/files/1/x.png", "/admin/users", "/import", "/recent"):
        response = anonymous.get(url)
        assert response.status_code == 303 and "/login" in response.headers["Location"], url
    assert anonymous.get("/api/search?q=x").status_code == 401
    assert anonymous.get("/healthz").status_code == 200
    assert anonymous.post("/new", {"path": "x", "title": "x"}).status_code == 303


def test_login_logout_and_redirect_safety(anonymous):
    bad = anonymous.post("/login", {"username": "erin", "password": "wrong"})
    assert bad.status_code == 401 and "Incorrect username or password" in text(bad)
    unknown = anonymous.post("/login", {"username": "nobody", "password": "wrong"})
    assert "Incorrect username or password" in text(unknown)  # same message: no account enumeration

    good = anonymous.post("/login?next=/w/home", {"username": "ERIN", "password": PASSWORD})
    assert good.status_code == 303 and good.headers["Location"] == "/w/home"
    assert anonymous.get("/w/home").status_code == 200
    out = anonymous.post("/logout", {"csrf_token": csrf_of(anonymous.get("/account"))})
    assert out.status_code == 303 and anonymous.get("/w/home").status_code == 303

    for evil in ("https://evil.example/", "//evil.example", "/\\evil.example", "javascript:alert(1)"):
        session = Session(anonymous.client.application)
        response = session.post(f"/login?next={evil}", {"username": "erin", "password": PASSWORD})
        assert response.headers["Location"] == "/", evil


def test_login_is_throttled(anonymous, db):
    for _ in range(MAX_LOGIN_FAILURES):
        assert anonymous.post("/login", {"username": "erin", "password": "nope"}).status_code == 401
    locked = anonymous.post("/login", {"username": "erin", "password": PASSWORD})
    assert locked.status_code == 401 and "Too many failed" in text(locked)
    actions = [r["action"] for r in db.execute("SELECT action FROM audit_log ORDER BY id")]
    assert actions.count("login_failed") == MAX_LOGIN_FAILURES and actions[-1] == "login_blocked"


def test_mistyped_secrets_in_the_username_box_are_not_stored(anonymous, db):
    """People type their password into the username field; it must not end up readable in the database."""
    secret = "Hunter2-typed-in-the-wrong-box"
    anonymous.post("/login", {"username": secret, "password": "x"})
    dump = "\n".join(str(tuple(row)) for table in ("audit_log", "login_failures") for row in db.execute(f"SELECT * FROM {table}"))
    assert secret not in dump and secret.lower() not in dump.lower()
    assert "(unknown account)" in dump


def test_session_cookie_and_security_headers(as_editor, app):
    response = as_editor.get("/w/home")
    headers = response.headers
    assert "script-src 'self'" in headers["Content-Security-Policy"] and "unsafe-inline" not in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY" and headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "same-origin" and headers["Cache-Control"] == "no-store"
    cookie = Session(app).post("/login", {"username": "erin", "password": PASSWORD}).headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert not re.search(r"<script(?![^>]*\bsrc=)", text(response))  # no inline scripts anywhere
    assert "style=" not in text(response)


def test_posts_without_a_csrf_token_are_refused(as_editor, db):
    response = as_editor.client.post("/new", data={"path": "kb/x", "title": "X", "body": "b"})
    assert response.status_code == 400
    assert as_editor.client.post("/api/preview", data={"body": "x"}).status_code == 400
    assert as_editor.post("/new", {"path": "kb/x", "title": "X", "body": "b", "csrf_token": "forged"}).status_code == 400
    assert pages.get_page(db, "kb/x") is None


# --------------------------------------------------------------------------- roles


def test_viewers_can_read_but_not_change_anything(as_viewer, as_editor, db):
    new_page(as_editor)
    assert as_viewer.get("/w/kb/first").status_code == 200
    assert "Edit" not in text(as_viewer.get("/w/kb/first")) or "/edit/kb/first" not in text(as_viewer.get("/w/kb/first"))
    for url in ("/new", "/edit/kb/first", "/move/kb/first", "/import"):
        assert as_viewer.get(url).status_code == 403, url
    for url in ("/new", "/edit/kb/first", "/delete/kb/first", "/reviewed/kb/first", "/restore/kb/first", "/move/kb/first"):
        assert as_viewer.post(url, {"title": "x", "body": "x", "path": "y", "new_path": "z"}).status_code == 403, url
    assert as_viewer.post("/api/preview", {"body": "x"}).status_code == 403
    assert as_viewer.post("/api/upload", {"file": (io.BytesIO(PNG), "a.png")}).status_code == 403
    assert pages.get_page(db, "kb/first")["rev"] == 1


def test_editors_cannot_reach_admin_pages(as_editor):
    for url in ("/admin/users", "/admin/audit", "/admin/trash"):
        assert as_editor.get(url).status_code == 403
    assert as_editor.post("/admin/users", {"username": "x", "display_name": "x", "role": "admin"}).status_code == 403
    assert as_editor.post("/admin/export").status_code == 403


# --------------------------------------------------------------------------- pages


def test_create_view_edit_history_flow(as_editor, db):
    created = new_page(as_editor, body="Hello **world**\n\n<script>alert(1)</script>\n\nSee [[Missing Page]].", tags="A, b")
    assert created.status_code == 303 and created.headers["Location"] == "/w/kb/first"
    page = text(as_editor.get("/w/kb/first"))
    assert "<strong>world</strong>" in page and "alert(1)" not in page and "Page created." in page
    assert 'class="wikilink wikilink-new" href="/new?path=kb/missing-page' in page

    assert new_page(as_editor).status_code == 400  # same path again
    assert as_editor.get("/w/KB/First/").status_code == 301  # non-canonical URLs redirect
    assert as_editor.get("/w/kb/nothing-here").status_code == 404
    assert "Create this page" in text(as_editor.get("/w/kb/nothing-here"))
    assert as_editor.get("/w/kb").status_code == 200  # folder implied by its child

    saved = as_editor.post("/edit/kb/first", {"title": "First", "body": "Changed", "base_rev": "1", "comment": "why", "tags": "a, b"})
    assert saved.status_code == 303
    history = text(as_editor.get("/history/kb/first"))
    assert "v2" in history and "why" in history
    assert "Changed" in text(as_editor.get("/diff/kb/first"))
    assert "Hello" in text(as_editor.get("/rev/kb/first?rev=1"))
    raw = as_editor.get("/raw/kb/first")
    assert raw.headers["Content-Disposition"] == 'attachment; filename="first.md"'
    assert text(raw).startswith("---\ntitle: First\n") and "tags:\n- a\n- b\n" in text(raw)

    restored = as_editor.post("/restore/kb/first", {"rev": "1"})
    assert restored.status_code == 303 and "Hello" in pages.get_page(db, "kb/first")["body"]
    audited = [r["action"] for r in db.execute("SELECT action FROM audit_log WHERE target = 'kb/first'")]
    assert audited == ["page_create", "page_update", "page_update"]


def test_conflicting_edit_keeps_the_writers_text(as_editor, as_admin, db):
    new_page(as_editor, body="original")
    as_admin.post("/edit/kb/first", {"title": "First", "body": "admin version", "base_rev": "1"})
    response = as_editor.post("/edit/kb/first", {"title": "First", "body": "editor version", "base_rev": "1"})
    assert response.status_code == 409
    page = text(response)
    assert "saved a newer version" in page and "editor version" in page and "admin version" in page
    assert 'name="base_rev" value="2"' in page  # rebased: saving again is a deliberate overwrite
    assert pages.get_page(db, "kb/first")["body"] == "admin version\n"


def test_move_delete_and_trash(as_editor, as_admin, db):
    new_page(as_editor)
    moved = as_editor.post("/move/kb/first", {"new_path": "guides/First Steps"})
    assert moved.headers["Location"] == "/w/guides/first-steps"
    assert as_editor.get("/w/kb/first").headers["Location"] == "/w/guides/first-steps"  # old links keep working

    assert as_editor.post("/delete/guides/first-steps").status_code == 303
    assert as_editor.get("/w/guides/first-steps").status_code == 404
    page_id = db.execute("SELECT id FROM pages WHERE path = 'guides/first-steps'").fetchone()["id"]
    assert "First" in text(as_admin.get("/admin/trash"))
    assert as_admin.post(f"/admin/trash/{page_id}", {"action": "restore"}).status_code == 303
    assert as_editor.get("/w/guides/first-steps").status_code == 200


def test_review_button_and_dashboard(as_editor, db):
    new_page(as_editor, review_interval_days="90")
    db.execute("UPDATE pages SET review_due = '2020-01-01' WHERE path = 'kb/first'")
    db.commit()
    assert "Overdue for review" in text(as_editor.get("/w/kb/first"))
    assert "First" in text(as_editor.get("/reviews")) and "First" in text(as_editor.get("/"))
    as_editor.post("/reviewed/kb/first")
    assert "Overdue for review" not in text(as_editor.get("/w/kb/first"))


def test_search_pages_and_api(as_editor):
    new_page(as_editor, title="Isolating a host", path="runbooks/isolate", body="Use the EDR <b>console</b>.")
    page = text(as_editor.get("/search?q=console"))
    assert "Isolating a host" in page and "<mark>console</mark>" in page
    assert "Nothing matches" in text(as_editor.get('/search?q=zzzz"<script>'))
    hits = as_editor.get("/api/search?q=isol").get_json()["results"]
    assert hits[0]["url"] == "/w/runbooks/isolate" and hits[0]["type"] == "KB article"


def test_templates_prefill_new_pages(as_editor):
    assert "Alert runbook" in text(as_editor.get("/new"))
    editor = text(as_editor.get("/new?template=templates/alert-runbook&parent=runbooks&title=Odd+Login"))
    assert "## Triage checklist" in editor and 'value="runbooks/odd-login"' in editor
    assert re.search(r'<option value="runbook"\s+selected', editor) and re.search(r'<option value="180"\s+selected', editor)
    # Only pages under /templates can be used as templates.
    assert "secret" not in text(as_editor.get("/new?template=home"))


# --------------------------------------------------------------------------- uploads & import


def test_uploads_are_restricted_and_served_inertly(as_editor, as_viewer):
    ok = as_editor.post("/api/upload", {"file": (io.BytesIO(PNG), "../../shot one.png")}, content_type="multipart/form-data")
    body = ok.get_json()
    assert ok.status_code == 200 and body["markdown"] == "![shot_one](/files/1/shot_one.png)"
    served = as_viewer.get(body["url"])
    assert served.data == PNG and served.mimetype == "image/png"
    assert "sandbox" in served.headers["Content-Security-Policy"] and served.headers["X-Content-Type-Options"] == "nosniff"

    for name in ("evil.html", "run.exe", "macro.docm", "page.php", "noextension"):
        response = as_editor.post("/api/upload", {"file": (io.BytesIO(b"<script>alert(1)</script>"), name)}, content_type="multipart/form-data")
        assert response.status_code == 400, name

    svg = as_editor.post("/api/upload", {"file": (io.BytesIO(b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"), "x.svg")}, content_type="multipart/form-data")
    served = as_editor.get(svg.get_json()["url"])
    assert "sandbox" in served.headers["Content-Security-Policy"]  # an SVG opened directly cannot script

    pdf = as_editor.post("/api/upload", {"file": (io.BytesIO(b"%PDF-1.4"), "doc.pdf")}, content_type="multipart/form-data")
    assert pdf.get_json()["markdown"] == "[doc.pdf](/files/3/doc.pdf)"
    assert as_editor.get("/files/3/doc.pdf").headers["Content-Disposition"].startswith("attachment")
    assert as_editor.get("/files/999/none.png").status_code == 404


def test_import_through_the_web_is_previewed_then_applied(as_editor, as_admin, db):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("sops/ir/ransomware.md", "---\ntype: playbook\n---\n# Ransomware\n\n![flow](flow.png) [see](../kb/faq.md)\n")
        z.writestr("sops/ir/flow.png", PNG)
        z.writestr("sops/kb/faq.md", "# FAQ\n")
    archive.seek(0)
    started = as_editor.post("/import", {"parent": "imported", "files": (archive, "sops.zip")}, content_type="multipart/form-data")
    assert started.status_code == 303
    review_url = started.headers["Location"]
    review = text(as_editor.get(review_url))
    assert "2 pages" in review and "/imported/ir/ransomware" in review and "Nothing has been saved yet" in review
    assert pages.get_page(db, "imported/ir/ransomware") is None  # preview only

    assert as_admin.get(review_url).status_code == 303  # someone else's staged import is not theirs to run
    done = as_editor.post(review_url, {"action": "confirm"})
    assert done.status_code == 200 and "Import finished" in text(done)
    page = pages.get_page(db, "imported/ir/ransomware")
    assert page["doc_type"] == "playbook" and "![flow](/files/1/flow.png)" in page["body"] and "(/w/imported/kb/faq)" in page["body"]
    assert as_editor.get(review_url).status_code == 303  # a finished import cannot be replayed

    nothing = as_editor.post("/import", {"parent": "x"}, content_type="multipart/form-data")
    assert nothing.status_code == 400 and "Choose some markdown files" in text(nothing)


# --------------------------------------------------------------------------- administration


def test_admin_creates_user_who_must_change_the_temporary_password(as_admin, app, db):
    created = text(as_admin.post("/admin/users", {"username": "newbie", "display_name": "New Person", "role": "editor"}))
    temporary = re.search(r"Temporary password</dt><dd><code>([^<]+)</code>", created).group(1)
    assert temporary not in text(as_admin.get("/admin/users"))  # shown exactly once

    session = Session(app)
    assert session.post("/login", {"username": "newbie", "password": temporary}).status_code == 303
    assert session.get("/w/home").headers["Location"].endswith("/account")  # nothing else until it is changed
    assert session.get("/api/search?q=x").status_code == 403
    token = csrf_of(session.get("/account"))
    weak = session.post("/account", {"csrf_token": token, "action": "password", "current_password": temporary, "new_password": "short", "confirm": "short"})
    assert weak.status_code == 400
    changed = session.post("/account", {"csrf_token": token, "action": "password", "current_password": temporary, "new_password": PASSWORD + "!", "confirm": PASSWORD + "!"})
    assert changed.status_code == 303 and session.get("/w/home").status_code == 200

    duplicate = as_admin.post("/admin/users", {"username": "NEWBIE", "display_name": "Again", "role": "viewer"})
    assert duplicate.status_code == 400 and "already taken" in text(duplicate)


def test_deactivating_a_user_ends_their_sessions(as_admin, as_editor, users):
    assert as_editor.get("/w/home").status_code == 200
    as_admin.post(f"/admin/users/{users['erin']['id']}", {"action": "deactivate"})
    assert as_editor.get("/w/home").status_code == 303
    locked_out = Session(as_editor.client.application).post("/login", {"username": "erin", "password": PASSWORD})
    assert locked_out.status_code == 401


def test_the_last_admin_cannot_be_removed(as_admin, users, db):
    admin_id = users["admin"]["id"]
    as_admin.post(f"/admin/users/{admin_id}", {"action": "role", "role": "viewer"})
    as_admin.post(f"/admin/users/{admin_id}", {"action": "deactivate"})
    row = db.execute("SELECT role, is_active FROM users WHERE id = ?", (admin_id,)).fetchone()
    assert (row["role"], row["is_active"]) == ("admin", 1)


def test_export_and_audit_log(as_admin, as_editor):
    new_page(as_editor)
    exported = as_admin.post("/admin/export")
    assert exported.mimetype == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(exported.data)).namelist()
    assert "kb/first.md" in names and "home.md" in names
    log = text(as_admin.get("/admin/audit"))
    assert "page_create" in log and "export" in log and "login" in log
    filtered = text(as_admin.get("/admin/audit?action=export"))
    assert "<code>export</code>" in filtered and "<code>page_create</code>" not in filtered


@pytest.mark.parametrize("url", ["/tags", "/tag/phishing", "/recent", "/reviews", "/import", "/account", "/search", "/w/templates"])
def test_remaining_pages_render(as_editor, url):
    new_page(as_editor, tags="phishing")
    assert as_editor.get(url).status_code == 200

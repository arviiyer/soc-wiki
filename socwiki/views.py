"""Wiki routes: reading, editing, history, search, import."""

from __future__ import annotations

import difflib
import sqlite3

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from markupsafe import Markup

from . import importer
from . import pages as pagelib
from .auth import has_role, list_users, require_role
from .db import get_db
from .exporter import page_markdown
from .files import INLINE_TYPES, UploadError, blob_path, store_attachment
from .util import clean_text, humanize, normalize_path, parent_path, slugify

bp = Blueprint("wiki", __name__)

FILE_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


# --------------------------------------------------------------------------- helpers


def get_tree() -> pagelib.Tree:
    if "tree" not in g:
        g.tree = pagelib.build_tree(get_db())
    return g.tree


def _canonical(raw_path: str) -> str:
    try:
        return normalize_path(raw_path)
    except ValueError:
        abort(404)


def _page_or_404(raw_path: str) -> sqlite3.Row:
    page = pagelib.get_page(get_db(), _canonical(raw_path))
    if page is None:
        abort(404)
    return page


def _owner_id(db: sqlite3.Connection, raw: str | None) -> int | None:
    try:
        owner_id = int(raw or 0)
    except ValueError:
        return None
    row = db.execute("SELECT id FROM users WHERE id = ? AND is_active = 1", (owner_id,)).fetchone()
    return row["id"] if row else None


def _form_fields(db: sqlite3.Connection) -> dict:
    form = request.form
    return {
        "title": form.get("title", ""),
        "body": form.get("body", ""),
        "doc_type": form.get("doc_type", pagelib.DEFAULT_DOC_TYPE),
        "status": form.get("status", "active"),
        "tags": form.get("tags", ""),
        "owner_id": _owner_id(db, form.get("owner_id")),
        "review_interval_days": form.get("review_interval_days", "0"),
    }


def _editor(db: sqlite3.Connection, **context):
    return render_template(
        "edit.html",
        users=list_users(db, active_only=True),
        review_intervals=pagelib.REVIEW_INTERVALS,
        known_tags=[row["tag"] for row in pagelib.tag_counts(db)],
        **context,
    )


def diff_rows(old: str, new: str, context: int = 3) -> list[tuple[str, str]]:
    """Unified diff as (kind, text) rows; kind is 'add', 'del', 'ctx' or 'hunk'."""
    rows: list[tuple[str, str]] = []
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=context)
    for line in lines:
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            rows.append(("hunk", line))
        elif line.startswith("+"):
            rows.append(("add", line[1:]))
        elif line.startswith("-"):
            rows.append(("del", line[1:]))
        else:
            rows.append(("ctx", line[1:]))
    return rows


def _ip() -> str | None:
    return request.remote_addr


# --------------------------------------------------------------------------- reading


@bp.get("/healthz")
def healthz():
    get_db().execute("SELECT 1").fetchone()
    return jsonify(status="ok")


@bp.get("/")
def home():
    db = get_db()
    home_page = pagelib.get_page(db, pagelib.HOME_PATH)
    intro = Markup(pagelib.render_page(db, home_page["body"], pagelib.HOME_PATH).html) if home_page else None
    sections = [n for n in get_tree().roots if n.path not in (pagelib.HOME_PATH, pagelib.TEMPLATE_ROOT)]
    overdue = pagelib.needs_review(db)
    return render_template(
        "home.html",
        home_page=home_page,
        intro=intro,
        sections=sections,
        recent=pagelib.recently_updated(db, 8),
        overdue=overdue[:5],
        overdue_total=len(overdue),
        stats=pagelib.stats(db),
    )


@bp.get("/w/<path:raw_path>")
def view(raw_path: str):
    db = get_db()
    path = _canonical(raw_path)
    if path != raw_path:
        return redirect(url_for("wiki.view", raw_path=path), code=301)
    page = pagelib.get_page(db, path)
    if page is None:
        target = pagelib.get_redirect(db, path)
        if target and pagelib.get_page(db, target) is not None:
            flash(f"/{path} has moved here.", "info")
            return redirect(url_for("wiki.view", raw_path=target))
        node = get_tree().get(path)
        return render_template(
            "missing.html", path=path, node=node, suggested_title=humanize(path.rsplit("/", 1)[-1])
        ), (200 if node else 404)

    rendered = pagelib.render_page(db, page["body"], path)
    return render_template(
        "page.html",
        page=page,
        html=Markup(rendered.html),
        toc=[item for item in rendered.toc if item.level <= 3],
        tags=pagelib.get_tags(db, page["id"]),
        node=get_tree().get(path),
        backlinks=pagelib.backlinks(db, path),
        review=pagelib.review_state(page),
    )


@bp.get("/raw/<path:raw_path>")
def raw(raw_path: str):
    page = _page_or_404(raw_path)
    filename = page["path"].rsplit("/", 1)[-1] + ".md"
    return Response(
        page_markdown(get_db(), page),
        mimetype="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@bp.get("/history/<path:raw_path>")
def history(raw_path: str):
    page = _page_or_404(raw_path)
    return render_template("history.html", page=page, revisions=pagelib.list_revisions(get_db(), page["id"]))


@bp.get("/rev/<path:raw_path>")
def revision(raw_path: str):
    db = get_db()
    page = _page_or_404(raw_path)
    rev = pagelib.get_revision(db, page["id"], request.args.get("rev", type=int) or 0)
    if rev is None:
        abort(404)
    rendered = pagelib.render_page(db, rev["body"], page["path"])
    return render_template("revision.html", page=page, rev=rev, html=Markup(rendered.html))


@bp.get("/diff/<path:raw_path>")
def diff(raw_path: str):
    db = get_db()
    page = _page_or_404(raw_path)
    b = request.args.get("b", type=int) or page["rev"]
    a = request.args.get("a", type=int) or max(b - 1, 1)
    old, new = pagelib.get_revision(db, page["id"], a), pagelib.get_revision(db, page["id"], b)
    if old is None or new is None:
        abort(404)
    return render_template(
        "diff.html", page=page, old=old, new=new,
        rows=diff_rows(old["body"], new["body"]),
        title_changed=old["title"] != new["title"],
    )  # fmt: skip


@bp.get("/recent")
def recent():
    page_no = max(request.args.get("page", 1, type=int), 1)
    per_page = 50
    changes = pagelib.recent_changes(get_db(), per_page + 1, (page_no - 1) * per_page)
    return render_template(
        "recent.html", changes=changes[:per_page], page_no=page_no, has_more=len(changes) > per_page
    )


@bp.get("/reviews")
def reviews():
    db = get_db()
    return render_template(
        "reviews.html",
        overdue=pagelib.needs_review(db),
        upcoming=[p for p in pagelib.needs_review(db, within_days=30) if pagelib.review_state(p)["days"] >= 0],
        review_state=pagelib.review_state,
    )


@bp.get("/tags")
def tags():
    return render_template("tags.html", tags=pagelib.tag_counts(get_db()))


@bp.get("/tag/<tag>")
def tag(tag: str):
    return render_template("tag.html", tag=tag, results=pagelib.pages_with_tag(get_db(), tag.lower()))


# --------------------------------------------------------------------------- search


@bp.get("/search")
def search():
    query = clean_text(request.args.get("q"), 200)
    results = pagelib.search(get_db(), query) if query else []
    return render_template("search.html", query=query, results=results)


@bp.get("/api/search")
def api_search():
    query = clean_text(request.args.get("q"), 200)
    results = pagelib.search(get_db(), query, limit=8) if query else []
    return jsonify(
        results=[
            {
                "url": url_for("wiki.view", raw_path=r["path"]),
                "title": r["title"],
                "path": r["path"],
                "type": pagelib.DOC_TYPES.get(r["doc_type"], r["doc_type"]),
                "type_key": r["doc_type"],
                "hue": pagelib.type_hue(r["doc_type"]),
                "status": r["status"],
            }
            for r in results
        ]
    )


# --------------------------------------------------------------------------- creating & editing


@bp.route("/new", methods=["GET", "POST"])
@require_role("editor")
def new():
    db = get_db()
    if request.method == "POST":
        fields = _form_fields(db)
        raw_path = request.form.get("path", "")
        try:
            page_id = pagelib.create_page(
                db, path=raw_path, author=g.user, comment=request.form.get("comment", ""), **fields
            )
        except (pagelib.PageError, ValueError) as exc:
            return _editor(db, page=None, form={**fields, "path": raw_path}, error=str(exc)), 400
        page = pagelib.get_page_by_id(db, page_id)
        pagelib.audit(db, g.user, "page_create", page["path"], page["title"], _ip())
        db.commit()
        flash("Page created.", "success")
        return redirect(url_for("wiki.view", raw_path=page["path"]), code=303)

    # Where the new page should go: an explicit path (from a red link) or under a parent.
    title = clean_text(request.args.get("title"), pagelib.MAX_TITLE)
    path = request.args.get("path", "").strip("/ ")
    parent = request.args.get("parent", "").strip("/ ")
    if not path and parent:
        path = f"{parent}/{slugify(title)}" if title else f"{parent}/"

    template_path = request.args.get("template")
    if template_path is None:
        return render_template(
            "new.html", templates=pagelib.list_templates(db), path=path, title=title, parent=parent
        )

    form = {
        "title": title, "path": path, "body": "", "doc_type": pagelib.DEFAULT_DOC_TYPE, "status": "active",
        "tags": "", "owner_id": g.user["id"], "review_interval_days": 0,
    }  # fmt: skip
    template = pagelib.get_page(db, template_path) if template_path != "blank" else None
    if template is not None and template["path"].startswith(pagelib.TEMPLATE_ROOT + "/"):
        form.update(
            body=template["body"],
            doc_type=template["doc_type"],
            review_interval_days=template["review_interval_days"] or 0,
        )
    return _editor(db, page=None, form=form, error=None)


@bp.route("/edit/<path:raw_path>", methods=["GET", "POST"])
@require_role("editor")
def edit(raw_path: str):
    db = get_db()
    page = _page_or_404(raw_path)
    if request.method == "GET":
        form = {**dict(page), "tags": ", ".join(pagelib.get_tags(db, page["id"]))}
        return _editor(db, page=page, form=form, base_rev=page["rev"], error=None)

    fields = _form_fields(db)
    base_rev = request.form.get("base_rev", type=int)
    reviewed = request.form.get("mark_reviewed") == "1"
    try:
        changed = pagelib.update_page(
            db, page, author=g.user, comment=request.form.get("comment", ""),
            base_rev=base_rev, mark_reviewed=reviewed, **fields,
        )  # fmt: skip
    except pagelib.EditConflict as conflict:
        # Keep what they typed, rebase onto the newest revision, and show what changed underneath.
        base = pagelib.get_revision(db, page["id"], base_rev or 0)
        return _editor(
            db, page=conflict.current, form=fields, base_rev=conflict.current["rev"], error=None,
            conflict={
                "by": conflict.current["updated_by_name"],
                "rev": conflict.current["rev"],
                "rows": diff_rows(base["body"] if base else "", conflict.current["body"]),
            },
        ), 409  # fmt: skip
    except pagelib.PageError as exc:
        return _editor(db, page=page, form=fields, base_rev=base_rev, error=str(exc)), 400

    if changed:
        pagelib.audit(db, g.user, "page_update", page["path"], f"rev {page['rev'] + 1}", _ip())
    if reviewed:
        pagelib.audit(db, g.user, "page_review", page["path"], "", _ip())
    db.commit()
    flash("Saved." if changed else "Saved (page details updated; the text did not change).", "success")
    return redirect(url_for("wiki.view", raw_path=page["path"]), code=303)


@bp.post("/reviewed/<path:raw_path>")
@require_role("editor")
def reviewed(raw_path: str):
    db = get_db()
    page = _page_or_404(raw_path)
    if not page["review_interval_days"]:
        flash("This page has no review cycle. Set one from Edit.", "info")
    else:
        pagelib.mark_reviewed(db, page, g.user)
        pagelib.audit(db, g.user, "page_review", page["path"], "", _ip())
        db.commit()
        flash("Marked as reviewed. Thank you.", "success")
    return redirect(url_for("wiki.view", raw_path=page["path"]), code=303)


@bp.post("/restore/<path:raw_path>")
@require_role("editor")
def restore(raw_path: str):
    db = get_db()
    page = _page_or_404(raw_path)
    rev = request.form.get("rev", type=int) or 0
    try:
        changed = pagelib.restore_revision(db, page, rev, g.user)
    except pagelib.PageError as exc:
        flash(str(exc), "error")
        return redirect(url_for("wiki.history", raw_path=page["path"]), code=303)
    if changed:
        pagelib.audit(db, g.user, "page_update", page["path"], f"restored rev {rev}", _ip())
        db.commit()
        flash(f"Restored revision {rev} as the newest version.", "success")
    else:
        flash(f"Revision {rev} is identical to the current version.", "info")
    return redirect(url_for("wiki.view", raw_path=page["path"]), code=303)


@bp.route("/move/<path:raw_path>", methods=["GET", "POST"])
@require_role("editor")
def move(raw_path: str):
    db = get_db()
    page = _page_or_404(raw_path)
    children = pagelib.descendants(db, page["path"])
    error = None
    new_path = page["path"]
    if request.method == "POST":
        new_path = request.form.get("new_path", "")
        try:
            moved = pagelib.move_page(
                db, page, new_path, with_children=request.form.get("with_children") == "1"
            )
        except (pagelib.PageError, ValueError) as exc:
            error = str(exc)
        else:
            for old, new in moved:
                pagelib.audit(db, g.user, "page_move", new, f"from /{old}", _ip())
            db.commit()
            flash(
                f"Moved {len(moved)} page{'s' if len(moved) != 1 else ''}. Old links keep working.", "success"
            )
            return redirect(url_for("wiki.view", raw_path=moved[0][1]), code=303)
    return render_template(
        "move.html", page=page, children=children, new_path=new_path, error=error
    ), (400 if error else 200)


@bp.post("/delete/<path:raw_path>")
@require_role("editor")
def delete(raw_path: str):
    db = get_db()
    page = _page_or_404(raw_path)
    pagelib.delete_page(db, page, g.user)
    pagelib.audit(db, g.user, "page_delete", page["path"], page["title"], _ip())
    db.commit()
    flash(f"“{page['title']}” was moved to the trash. An admin can restore it.", "success")
    parent = parent_path(page["path"])
    return redirect(url_for("wiki.view", raw_path=parent) if parent else url_for("wiki.home"), code=303)


# --------------------------------------------------------------------------- editor APIs


@bp.post("/api/preview")
@require_role("editor")
def api_preview():
    body = request.form.get("body", "")
    if len(body) > pagelib.MAX_BODY_CHARS:
        return jsonify(error="Page is too long to preview."), 413
    try:
        path = normalize_path(request.form.get("path", ""))
    except ValueError:
        path = None
    return jsonify(html=pagelib.render_page(get_db(), body, path).html)


@bp.post("/api/upload")
@require_role("editor")
def api_upload():
    db = get_db()
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="No file was received."), 400
    cfg = current_app.config["SOCWIKI"]
    data = upload.read(cfg.max_upload_mb * 1024 * 1024 + 1)
    page = None
    try:
        page = pagelib.get_page(db, normalize_path(request.form.get("path", "")))
    except ValueError:
        pass
    try:
        stored = store_attachment(
            db, cfg, filename=upload.filename, data=data, user_id=g.user["id"],
            page_id=page["id"] if page else None,
        )  # fmt: skip
    except UploadError as exc:
        return jsonify(error=str(exc)), 400
    pagelib.audit(db, g.user, "upload", stored["url"], page["path"] if page else "", _ip())
    db.commit()
    label = stored["filename"].rsplit(".", 1)[0] if stored["is_image"] else stored["filename"]
    markdown = f"{'!' if stored['is_image'] else ''}[{label}]({stored['url']})"
    return jsonify(url=stored["url"], filename=stored["filename"], is_image=stored["is_image"], markdown=markdown)


@bp.get("/files/<int:file_id>/<path:name>")
def file(file_id: int, name: str):
    row = get_db().execute("SELECT * FROM attachments WHERE id = ?", (file_id,)).fetchone()
    if row is None or row["filename"] != name:  # the name must match too: ids alone are guessable
        abort(404)
    source = blob_path(current_app.config["SOCWIKI"], row["sha256"])
    if not source.exists():
        abort(404)
    response = send_file(
        source,
        mimetype=row["mime"],
        as_attachment=row["mime"] not in INLINE_TYPES,
        download_name=row["filename"],
        conditional=True,
        max_age=0,
    )
    # Uploaded content is never allowed to script, even when opened directly (e.g. an SVG).
    response.headers["Content-Security-Policy"] = FILE_CSP
    response.headers["Cache-Control"] = "no-store"  # shared workstations: nothing stays after sign-out
    return response


# --------------------------------------------------------------------------- import


@bp.route("/import", methods=["GET", "POST"])
@require_role("editor")
def import_start():
    db = get_db()
    cfg = current_app.config["SOCWIKI"]
    options = {
        "parent": request.values.get("parent", "").strip("/ "),
        "on_conflict": request.form.get("on_conflict", "skip"),
        "default_type": request.form.get("default_type", pagelib.DEFAULT_DOC_TYPE),
        "review_interval_days": request.form.get("review_interval_days", 0, type=int) or 0,
    }
    error = None
    if request.method == "POST":
        uploads = [
            (upload.filename, upload.read())
            for field in ("files", "folder")
            for upload in request.files.getlist(field)
            if upload.filename
        ]
        try:
            if not uploads:
                raise importer.ImportProblem("Choose some markdown files, a folder, or a zip to import.")
            sources, skipped = importer.sources_from_uploads(uploads, max_total=cfg.max_import_mb * 1024 * 1024)
            plan, blobs = importer.build_plan(db, sources, skipped, **options)
        except (importer.ImportProblem, ValueError) as exc:
            error = str(exc)
        else:
            token = importer.stage_plan(cfg, plan, blobs, g.user["id"])
            return redirect(url_for("wiki.import_review", token=token), code=303)
    return render_template(
        "import.html", options=options, review_intervals=pagelib.REVIEW_INTERVALS, error=error,
        max_mb=cfg.max_import_mb,
    ), (400 if error else 200)  # fmt: skip


@bp.route("/import/<token>", methods=["GET", "POST"])
@require_role("editor")
def import_review(token: str):
    db = get_db()
    cfg = current_app.config["SOCWIKI"]
    try:
        plan = importer.load_plan(cfg, token, g.user["id"])
    except importer.ImportProblem as exc:
        flash(str(exc), "error")
        return redirect(url_for("wiki.import_start"), code=303)

    if request.method == "POST":
        if request.form.get("action") != "confirm":
            importer.discard_plan(cfg, token)
            flash("Import cancelled. Nothing was changed.", "info")
            return redirect(url_for("wiki.import_start"), code=303)
        result = importer.apply_plan(db, cfg, plan, importer.staged_blob_reader(cfg, token), g.user)
        pagelib.audit(
            db, g.user, "import", plan["options"]["parent"] or "/",
            f"{len(result['created'])} created, {len(result['updated'])} updated", _ip(),
        )  # fmt: skip
        db.commit()
        importer.discard_plan(cfg, token)
        g.pop("tree", None)
        return render_template("import_done.html", result=result, plan=plan)

    return render_template("import_review.html", plan=plan, counts=importer.plan_counts(plan), token=token)


# --------------------------------------------------------------------------- template helpers


def register_helpers(app) -> None:
    app.add_template_global(get_tree, "nav_tree")
    app.add_template_global(has_role, "has_role")
    app.add_template_global(pagelib.DOC_TYPES, "doc_types")
    app.add_template_global(pagelib.type_hue, "type_hue")
    app.add_template_global(pagelib.STATUSES, "statuses")
    app.add_template_global(pagelib.TEMPLATE_ROOT, "template_root")

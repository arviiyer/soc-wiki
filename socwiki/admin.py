"""Administration: accounts, audit log, trash, full export."""

from __future__ import annotations

import tempfile

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for

from . import pages as pagelib
from .auth import (
    ROLES,
    active_admin_count,
    clear_login_failures,
    create_user,
    get_user,
    list_users,
    require_role,
    revoke_sessions,
    set_password,
    temporary_password,
)
from .db import get_db
from .exporter import export_zip
from .files import delete_unreferenced
from .util import clean_text, utcnow

bp = Blueprint("admin", __name__, url_prefix="/admin")


def _users_page(db, **context):
    return render_template("admin_users.html", users=list_users(db), roles=ROLES, **context)


@bp.route("/users", methods=["GET", "POST"])
@require_role("admin")
def users():
    db = get_db()
    if request.method == "GET":
        return _users_page(db)
    form = {
        "username": clean_text(request.form.get("username"), 64),
        "display_name": clean_text(request.form.get("display_name"), 80),
        "role": request.form.get("role", "editor"),
    }
    password = temporary_password()
    try:
        create_user(db, password=password, must_change_password=True, **form)
    except ValueError as exc:
        return _users_page(db, error=str(exc), form=form), 400
    pagelib.audit(db, g.user, "user_create", form["username"], f"role {form['role']}", request.remote_addr)
    db.commit()
    # Shown exactly once, in this response; it is never stored in readable form.
    return _users_page(db, credentials={"username": form["username"], "password": password})


@bp.post("/users/<int:user_id>")
@require_role("admin")
def user_update(user_id: int):
    db = get_db()
    target = get_user(db, user_id)
    if target is None:
        abort(404)
    action = request.form.get("action")
    is_self = target["id"] == g.user["id"]
    last_admin = target["role"] == "admin" and target["is_active"] and active_admin_count(db) <= 1

    if action == "role":
        role = request.form.get("role", "")
        if role not in ROLES:
            abort(400)
        if last_admin and role != "admin":
            flash("That is the only administrator. Make someone else an admin first.", "error")
        else:
            db.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
            pagelib.audit(db, g.user, "user_update", target["username"], f"role {role}", request.remote_addr)
            flash(f"{target['display_name']} is now {ROLES[role].lower()}.", "success")
    elif action == "deactivate":
        if is_self:
            flash("You cannot deactivate your own account.", "error")
        elif last_admin:
            flash("That is the only administrator. Make someone else an admin first.", "error")
        else:
            db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
            revoke_sessions(db, user_id)
            pagelib.audit(db, g.user, "user_update", target["username"], "deactivated", request.remote_addr)
            flash(f"{target['display_name']} was deactivated and signed out everywhere.", "success")
    elif action == "activate":
        db.execute("UPDATE users SET is_active = 1 WHERE id = ?", (user_id,))
        pagelib.audit(db, g.user, "user_update", target["username"], "reactivated", request.remote_addr)
        flash(f"{target['display_name']} was reactivated.", "success")
    elif action == "reset_password":
        password = temporary_password()
        set_password(db, user_id, password, must_change=True)
        revoke_sessions(db, user_id, keep_current=is_self)
        clear_login_failures(db, target["username"])
        pagelib.audit(db, g.user, "password_reset", target["username"], "", request.remote_addr)
        db.commit()
        return _users_page(db, credentials={"username": target["username"], "password": password})
    else:
        abort(400)
    db.commit()
    return redirect(url_for("admin.users"), code=303)


@bp.get("/audit")
@require_role("admin")
def audit_log():
    db = get_db()
    page_no = max(request.args.get("page", 1, type=int), 1)
    action = clean_text(request.args.get("action"), 40)
    who = clean_text(request.args.get("user"), 64)
    where, params = ["1 = 1"], []
    if action:
        where.append("action = ?")
        params.append(action)
    if who:
        where.append("username = ? COLLATE NOCASE")
        params.append(who)
    per_page = 100
    rows = db.execute(
        f"SELECT * FROM audit_log WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ? OFFSET ?",
        (*params, per_page + 1, (page_no - 1) * per_page),
    ).fetchall()
    actions = [r["action"] for r in db.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]
    return render_template(
        "admin_audit.html", rows=rows[:per_page], has_more=len(rows) > per_page, page_no=page_no,
        actions=actions, action=action, who=who,
    )  # fmt: skip


@bp.get("/trash")
@require_role("admin")
def trash():
    rows = get_db().execute(
        "SELECT p.id, p.path, p.title, p.deleted_at, u.display_name AS deleted_by_name "
        "FROM pages p LEFT JOIN users u ON u.id = p.deleted_by "
        "WHERE p.deleted_at IS NOT NULL ORDER BY p.deleted_at DESC"
    ).fetchall()
    return render_template("admin_trash.html", rows=rows)


@bp.post("/trash/<int:page_id>")
@require_role("admin")
def trash_action(page_id: int):
    db = get_db()
    action = request.form.get("action")
    stale_blobs = []
    try:
        if action == "restore":
            page = pagelib.restore_page(db, page_id)
            pagelib.audit(db, g.user, "page_restore", page["path"], page["title"], request.remote_addr)
            flash(f"Restored “{page['title']}”.", "success")
        elif action == "purge":
            referenced = pagelib.attachment_refs(db, page_id)
            page = pagelib.purge_page(db, page_id)
            stale_blobs = delete_unreferenced(db, current_app.config["SOCWIKI"], referenced)
            pagelib.audit(db, g.user, "page_purge", page["path"], page["title"], request.remote_addr)
            flash(f"Permanently deleted “{page['title']}”, its history and the files only it used.", "success")
        else:
            abort(400)
    except pagelib.PageError as exc:
        flash(str(exc), "error")
    db.commit()
    for blob in stale_blobs:  # after the commit: a rollback must never leave rows without their files
        blob.unlink(missing_ok=True)
    return redirect(url_for("admin.trash"), code=303)


@bp.post("/export")
@require_role("admin")
def export():
    db = get_db()
    out = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    counts = export_zip(db, current_app.config["SOCWIKI"], out)
    out.seek(0)
    pagelib.audit(db, g.user, "export", "/", f"{counts['pages']} pages, {counts['files']} files", request.remote_addr)
    db.commit()
    name = f"soc-wiki-export-{utcnow()[:10]}.zip"
    return send_file(out, mimetype="application/zip", as_attachment=True, download_name=name)

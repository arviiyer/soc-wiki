"""Accounts, sessions, CSRF and the login / first-run setup / account pages.

Everything except the login page, first-run setup, static files and the health
check requires a signed-in user. Roles: viewer < editor < admin.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import unicodedata
from datetime import timedelta
from functools import wraps
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from .db import delete_setting, get_db, get_setting, set_setting
from .pages import audit
from .util import clean_text, parse_ts, utcnow

bp = Blueprint("auth", __name__)

ROLES = {"viewer": "Viewer", "editor": "Editor", "admin": "Admin"}
_ROLE_RANK = {"viewer": 0, "editor": 1, "admin": 2}

MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 256
MAX_LOGIN_FAILURES = 5
LOCKOUT_MINUTES = 15
ABSOLUTE_SESSION_DAYS = 7               # a session ends after this long, however active it is
SMALL_BODY_LIMIT = 64 * 1024            # sign-in, setup and every plain (urlencoded) form
EDITOR_BODY_LIMIT = 16 * 1024 * 1024    # multipart page saves and previews

PUBLIC_ENDPOINTS = {"auth.login", "auth.setup", "static", "wiki.healthz"}
PASSWORD_CHANGE_ENDPOINTS = {"auth.account", "auth.logout", "static"}

# Checked when the username is unknown, so both cases take the same time.
_DUMMY_HASH = generate_password_hash(secrets.token_urlsafe(16))


# --------------------------------------------------------------------------- users


def hash_password(password: str) -> str:
    return generate_password_hash(password, method="scrypt")


def password_problem(password: str, username: str = "") -> str | None:
    if len(password) < MIN_PASSWORD_LEN:
        return f"Use at least {MIN_PASSWORD_LEN} characters. A passphrase of a few words works well."
    if len(password) > MAX_PASSWORD_LEN:
        return f"Use at most {MAX_PASSWORD_LEN} characters."
    if username and password.lower() == username.lower():
        return "The password cannot be the same as the username."
    if len(set(password)) < 5:
        return "That password is too repetitive."
    return None


def username_problem(username: str) -> str | None:
    if not 2 <= len(username) <= 64:
        return "Usernames are 2 to 64 characters."
    if not all(c.isalnum() or c in "._-@" for c in username):
        return "Usernames may contain letters, digits and . _ - @"
    return None


def any_users(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def get_user(db: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def get_user_by_username(db: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()


def list_users(db: sqlite3.Connection, *, active_only: bool = False) -> list[sqlite3.Row]:
    sql = "SELECT * FROM users"
    if active_only:
        sql += " WHERE is_active = 1"
    return db.execute(sql + " ORDER BY display_name COLLATE NOCASE").fetchall()


def _fold(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold()


def display_name_problem(db: sqlite3.Connection, display_name: str, user_id: int | None = None) -> str | None:
    """A display name may not pass for another account: not its name, nor its username."""
    wanted = _fold(display_name)
    for row in db.execute("SELECT id, username, display_name FROM users"):
        if row["id"] != user_id and wanted in (_fold(row["display_name"]), _fold(row["username"])):
            return "Another account already uses that name. Choose one that tells you apart."
    return None


def create_user(
    db: sqlite3.Connection,
    *,
    username: str,
    display_name: str,
    password: str,
    role: str = "editor",
    must_change_password: bool = False,
) -> int:
    username = clean_text(username, 64)
    display_name = clean_text(display_name, 80) or username
    problem = username_problem(username) or password_problem(password, username)
    if problem:
        raise ValueError(problem)
    if role not in ROLES:
        raise ValueError("Unknown role.")
    if get_user_by_username(db, username) is not None:
        raise ValueError(f"The username “{username}” is already taken.")
    problem = display_name_problem(db, display_name)
    if problem:
        raise ValueError(problem)
    cur = db.execute(
        "INSERT INTO users (username, display_name, password_hash, role, must_change_password, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (username, display_name, hash_password(password), role, int(must_change_password), utcnow()),
    )
    return cur.lastrowid


def set_password(db: sqlite3.Connection, user_id: int, password: str, *, must_change: bool = False) -> None:
    db.execute(
        "UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
        (hash_password(password), int(must_change), user_id),
    )


def temporary_password() -> str:
    return secrets.token_urlsafe(12)


def active_admin_count(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1").fetchone()[0]


def ensure_setup_token(db: sqlite3.Connection) -> str | None:
    """While no account exists, first-run setup is guarded by a token shown only on the server."""
    if any_users(db):
        return None
    token = get_setting(db, "setup_token")
    if token is None:
        token = secrets.token_urlsafe(18)
        set_setting(db, "setup_token", token)
        db.commit()
    return token


# --------------------------------------------------------------------------- sessions & CSRF


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(db: sqlite3.Connection, user: sqlite3.Row) -> None:
    token = secrets.token_urlsafe(32)
    now = utcnow()
    session.clear()  # new identity, new cookie contents: defeats session fixation
    session["sid"] = token
    session["csrf"] = secrets.token_urlsafe(32)
    session.permanent = True
    db.execute(
        "INSERT INTO sessions (token_hash, user_id, created_at, last_seen_at, ip, user_agent) VALUES (?, ?, ?, ?, ?, ?)",
        (_hash_token(token), user["id"], now, now, request.remote_addr, (request.user_agent.string or "")[:200]),
    )
    db.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, user["id"]))


def end_session(db: sqlite3.Connection) -> None:
    token = session.get("sid")
    if token:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),))
    session.clear()


def revoke_sessions(db: sqlite3.Connection, user_id: int, *, keep_current: bool = False) -> None:
    current = _hash_token(session["sid"]) if keep_current and session.get("sid") else ""
    db.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, current))


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def _csrf_ok() -> bool:
    expected = session.get("csrf")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    return bool(expected) and hmac.compare_digest(expected.encode(), supplied.encode())


def _load_user() -> None:
    g.user = None
    token = session.get("sid")
    if not token:
        return
    db = get_db()
    row = db.execute(
        "SELECT u.*, s.token_hash AS session_hash, s.last_seen_at AS session_seen, s.created_at AS session_born "
        "FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
        (_hash_token(token),),
    ).fetchone()
    if row is None or not row["is_active"]:
        session.pop("sid", None)
        return
    now = parse_ts(utcnow())
    idle = now - parse_ts(row["session_seen"])
    age = now - parse_ts(row["session_born"])
    if idle > timedelta(hours=current_app.config["SOCWIKI"].session_hours) or age > timedelta(days=ABSOLUTE_SESSION_DAYS):
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (row["session_hash"],))
        db.commit()
        session.pop("sid", None)
        return
    if idle > timedelta(seconds=60):
        db.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (utcnow(), row["session_hash"]))
        db.commit()
    g.user = row


def _wants_json() -> bool:
    return request.path.startswith("/api/")


def safe_next(target: str | None) -> str:
    """Only ever redirect to a path on this site."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return url_for("wiki.home")
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return url_for("wiki.home")
    return target


def _limit_request_body() -> None:
    """Cap the body size before anything parses it.

    Werkzeug reads a urlencoded body whole and splits it in memory (tens of times its
    size), so only multipart requests from signed-in users get large limits; everything
    else, including every request a signed-out visitor can make, is a small form.
    """
    if request.mimetype != "multipart/form-data" or g.user is None:
        request.max_content_length = SMALL_BODY_LIMIT
        return
    cfg = current_app.config["SOCWIKI"]
    if request.endpoint == "wiki.import_start":
        request.max_content_length = cfg.max_import_mb * 1024 * 1024
    elif request.endpoint == "wiki.api_upload":
        request.max_content_length = cfg.max_upload_mb * 1024 * 1024 + 64 * 1024
    else:
        request.max_content_length = EDITOR_BODY_LIMIT


def before_request():
    _load_user()
    _limit_request_body()
    endpoint = request.endpoint or ""
    unsafe = request.method not in ("GET", "HEAD", "OPTIONS")

    if endpoint not in PUBLIC_ENDPOINTS and g.user is None:
        if _wants_json():
            return jsonify(error="You are signed out. Sign in again in another tab, then retry."), 401
        if not any_users(get_db()):
            return redirect(url_for("auth.setup"))
        if unsafe:  # e.g. the session expired while a form was open: return to where they were
            referrer = urlsplit(request.referrer or "")
            target = referrer.path if referrer.netloc == request.host else ""
        else:
            target = request.full_path.rstrip("?")
        return redirect(url_for("auth.login", next=safe_next(target)), code=303)

    if unsafe and not _csrf_ok():
        if _wants_json():
            return jsonify(error="This page is out of date. Reload it and try again."), 400
        abort(400, description="This form expired. Go back, reload the page and try again.")

    if g.user is not None and g.user["must_change_password"] and endpoint not in PASSWORD_CHANGE_ENDPOINTS:
        if _wants_json():
            return jsonify(error="Choose a new password first."), 403
        flash("Choose a new password to finish signing in.", "info")
        return redirect(url_for("auth.account"))
    return None


def has_role(minimum: str) -> bool:
    user = g.get("user")
    return user is not None and _ROLE_RANK[user["role"]] >= _ROLE_RANK[minimum]


def require_role(minimum: str):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not has_role(minimum):
                if _wants_json():
                    return jsonify(error="Your account does not have permission to do that."), 403
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


# --------------------------------------------------------------------------- login throttling


def _failure_key(username: str) -> str:
    """What we store for a failed sign-in instead of the name that was typed.

    People regularly type their password into the username box. Keeping a keyed hash
    means that mistake never lands in the database in readable form.
    """
    secret = current_app.secret_key
    secret = secret.encode() if isinstance(secret, str) else secret
    return hmac.new(secret, username.strip().lower().encode(), hashlib.sha256).hexdigest()


def _recent_failures(db: sqlite3.Connection, username: str) -> int:
    cutoff = (parse_ts(utcnow()) - timedelta(minutes=LOCKOUT_MINUTES)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return db.execute(
        # Counted per account AND address, so nobody can lock a colleague out from elsewhere.
        "SELECT COUNT(*) FROM login_failures WHERE username = ? AND ip IS ? AND ts > ?",
        (_failure_key(username), request.remote_addr, cutoff),
    ).fetchone()[0]


def _record_failure(db: sqlite3.Connection, username: str) -> None:
    now = utcnow()
    day_ago = (parse_ts(now) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.execute("DELETE FROM login_failures WHERE ts < ?", (day_ago,))
    db.execute(
        "INSERT INTO login_failures (username, ip, ts) VALUES (?, ?, ?)",
        (_failure_key(username), request.remote_addr, now),
    )


def clear_login_failures(db: sqlite3.Connection, username: str) -> None:
    db.execute("DELETE FROM login_failures WHERE username = ?", (_failure_key(username),))


# --------------------------------------------------------------------------- routes


@bp.route("/login", methods=["GET", "POST"])
def login():
    db = get_db()
    if not any_users(db):
        return redirect(url_for("auth.setup"))
    next_url = safe_next(request.values.get("next"))
    if g.user is not None:
        return redirect(next_url)

    error = None
    username = ""
    if request.method == "POST":
        username = clean_text(request.form.get("username"), 64)
        password = request.form.get("password", "")
        user = get_user_by_username(db, username)
        # The audit log names real accounts only; whatever else was typed is not recorded.
        attempted = user["username"] if user else "(unknown account)"
        if _recent_failures(db, username) >= MAX_LOGIN_FAILURES:
            error = f"Too many failed sign-in attempts. Wait {LOCKOUT_MINUTES} minutes and try again."
            audit(db, None, "login_blocked", attempted, "locked out", request.remote_addr)
            db.commit()
        else:
            valid = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password)
            if user is not None and valid and user["is_active"]:
                clear_login_failures(db, username)
                start_session(db, user)
                audit(db, user, "login", user["username"], "", request.remote_addr)
                db.commit()
                return redirect(next_url, code=303)
            _record_failure(db, username)
            audit(db, None, "login_failed", attempted, "", request.remote_addr)
            db.commit()
            error = "Incorrect username or password."
    return render_template("login.html", error=error, username=username, next_url=next_url), (401 if error else 200)


@bp.post("/logout")
def logout():
    db = get_db()
    if g.user is not None:
        audit(db, g.user, "logout", g.user["username"], "", request.remote_addr)
    end_session(db)
    db.commit()
    return redirect(url_for("auth.login"), code=303)


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """First run only: create the initial administrator, guarded by the server-side setup token."""
    db = get_db()
    if any_users(db):
        return redirect(url_for("auth.login"))
    expected = ensure_setup_token(db)
    error = None
    form = {"username": "", "display_name": ""}
    if request.method == "POST":
        form["username"] = clean_text(request.form.get("username"), 64)
        form["display_name"] = clean_text(request.form.get("display_name"), 80)
        password = request.form.get("password", "")
        supplied = request.form.get("setup_token", "").strip()
        if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
            error = "That setup token is not correct. It is printed in the server log when SOC Wiki starts."
        elif password != request.form.get("confirm", ""):
            error = "The two passwords do not match."
        else:
            try:
                user_id = create_user(
                    db, username=form["username"], display_name=form["display_name"],
                    password=password, role="admin",
                )  # fmt: skip
            except ValueError as exc:
                error = str(exc)
            else:
                delete_setting(db, "setup_token")
                user = get_user(db, user_id)
                start_session(db, user)
                audit(db, user, "setup", user["username"], "created first administrator", request.remote_addr)
                db.commit()
                flash("Welcome. Your administrator account is ready.", "success")
                return redirect(url_for("wiki.home"), code=303)
    return render_template("setup.html", error=error, form=form), (400 if error else 200)


@bp.route("/account", methods=["GET", "POST"])
def account():
    db = get_db()
    user = g.user
    error = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "profile":
            display_name = clean_text(request.form.get("display_name"), 80)
            if not display_name:
                error = "Display name cannot be empty."
            else:
                error = display_name_problem(db, display_name, user["id"])
            if error is None:
                db.execute("UPDATE users SET display_name = ? WHERE id = ?", (display_name, user["id"]))
                db.commit()
                flash("Profile updated.", "success")
                return redirect(url_for("auth.account"), code=303)
        elif action == "password":
            new = request.form.get("new_password", "")
            throttle_key = "password-change:" + user["username"]
            if _recent_failures(db, throttle_key) >= MAX_LOGIN_FAILURES:
                error = f"Too many incorrect attempts. Wait {LOCKOUT_MINUTES} minutes and try again."
            elif not check_password_hash(user["password_hash"], request.form.get("current_password", "")):
                _record_failure(db, throttle_key)
                db.commit()
                error = "Your current password is not correct."
            elif new != request.form.get("confirm", ""):
                error = "The two new passwords do not match."
            elif check_password_hash(user["password_hash"], new):
                error = "Choose a password different from your current one."
            else:
                error = password_problem(new, user["username"])
            if error is None:
                set_password(db, user["id"], new)
                revoke_sessions(db, user["id"], keep_current=True)
                audit(db, user, "password_change", user["username"], "", request.remote_addr)
                db.commit()
                flash("Password changed. Other devices have been signed out.", "success")
                return redirect(url_for("wiki.home"), code=303)
    return render_template("account.html", error=error), (400 if error else 200)

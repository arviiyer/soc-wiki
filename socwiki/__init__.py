"""SOC Wiki: a self-hosted, markdown-native wiki for runbooks, SOPs and KB articles."""

from __future__ import annotations

import os
import secrets
import sys
from datetime import timedelta

from flask import Flask, g, render_template, request, url_for
from markupsafe import Markup
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import Config, load_config

__version__ = "0.1.0"

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)

_ERROR_TEXT = {
    400: ("That request could not be processed", "Go back, reload the page and try again."),
    403: ("You do not have access to that", "Your account role does not allow this action. Ask a wiki admin if you need it."),
    404: ("Page not found", "There is nothing at this address."),
    405: ("That action is not available here", "Go back and try again."),
    413: ("That upload is too large", "Split it into smaller pieces and try again."),
    500: ("Something went wrong on the server", "The error was logged. Try again, and tell a wiki admin if it keeps happening."),
}


def create_app(config: Config | None = None) -> Flask:
    from . import admin, auth, views
    from .db import close_db, connect, get_setting, init_db, set_setting
    from .pages import set_doc_types
    from .seed import seed_initial

    cfg = config or load_config()
    set_doc_types(cfg.doc_types, cfg.default_doc_type)
    for directory in (cfg.data_dir, cfg.files_dir, cfg.tmp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cfg.data_dir, 0o700)  # the database and attachments are for this service only
    except OSError:
        pass

    conn = connect(cfg.db_path)
    try:
        init_db(conn)
        secret_key = get_setting(conn, "secret_key")
        if secret_key is None:
            secret_key = secrets.token_hex(32)
            set_setting(conn, "secret_key", secret_key)
            conn.commit()
        seed_initial(conn)
        setup_token = auth.ensure_setup_token(conn)
    finally:
        conn.close()

    app = Flask(__name__)
    app.config.update(
        SOCWIKI=cfg,
        SECRET_KEY=secret_key,
        SESSION_COOKIE_NAME="socwiki_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg.secure_cookies,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=cfg.session_hours),
        MAX_CONTENT_LENGTH=cfg.max_import_mb * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=8 * 1024 * 1024,   # page bodies arrive as form fields
        MAX_FORM_PARTS=20_000,                  # folder imports send one part per file
        SEND_FILE_MAX_AGE_DEFAULT=3600,
    )
    if cfg.proxy_hops:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=cfg.proxy_hops, x_proto=cfg.proxy_hops, x_host=cfg.proxy_hops)

    app.teardown_appcontext(close_db)
    app.before_request(auth.before_request)
    app.register_blueprint(auth.bp)
    app.register_blueprint(views.bp)
    app.register_blueprint(admin.bp)
    views.register_helpers(app)
    _register_template_helpers(app, cfg)

    @app.after_request
    def security_headers(response):
        headers = response.headers
        headers.setdefault("Content-Security-Policy", CSP)
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "same-origin")
        headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if cfg.secure_cookies:
            headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if request.endpoint != "static":
            headers.setdefault("Cache-Control", "no-store")  # shared SOC workstations: nothing lingers
        return response

    @app.errorhandler(HTTPException)
    def http_error(error: HTTPException):
        if request.path.startswith("/api/"):
            return {"error": error.description or error.name}, error.code
        title, hint = _ERROR_TEXT.get(error.code, (error.name, ""))
        if error.code == 400 and error.description and "browser (or proxy)" not in error.description:
            hint = error.description
        return render_template("error.html", code=error.code, title=title, hint=hint), error.code

    @app.errorhandler(Exception)
    def server_error(error: Exception):
        app.logger.exception("Unhandled error on %s %s", request.method, request.path)
        if request.path.startswith("/api/"):
            return {"error": "Server error. It was logged."}, 500
        title, hint = _ERROR_TEXT[500]
        return render_template("error.html", code=500, title=title, hint=hint), 500

    if setup_token:
        print(
            "\n  SOC Wiki has no accounts yet.\n"
            "  Open the site and create the first administrator with this setup token:\n\n"
            f"      {setup_token}\n",
            file=sys.stderr,
            flush=True,
        )
    return app


def _register_template_helpers(app: Flask, cfg: Config) -> None:
    from .auth import csrf_token
    from .util import humanize

    static_versions: dict[str, str] = {}

    def static_url(filename: str) -> str:
        """Static URL with a cache-busting version derived from the file's mtime."""
        version = static_versions.get(filename)
        if version is None or app.debug:
            try:
                version = str(int(os.path.getmtime(os.path.join(app.static_folder, filename))))
            except OSError:
                version = __version__
            static_versions[filename] = version
        return url_for("static", filename=filename, v=version)

    @app.context_processor
    def inject():
        return {"site_name": cfg.site_name, "user": g.get("user"), "version": __version__}

    app.add_template_global(csrf_token, "csrf_token")
    app.add_template_global(static_url, "static_url")

    @app.template_filter("ts")
    def ts_filter(value: str | None, fmt: str = "relative") -> Markup:
        """<time> element; the browser rewrites it into the viewer's own timezone."""
        if not value:
            return Markup("")
        fallback = value[:16].replace("T", " ") + (" UTC" if "T" in value else "")
        return Markup('<time datetime="{}" data-format="{}">{}</time>').format(value, fmt, fallback)

    @app.template_filter("filesize")
    def filesize_filter(size: int) -> str:
        for unit in ("bytes", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
            size /= 1024
        return str(size)

    @app.template_filter("plural")
    def plural_filter(count: int, noun: str, plural: str | None = None) -> str:
        return f"{count:,} {noun if count == 1 else (plural or noun + 's')}"

    app.add_template_filter(humanize, "humanize")

"""Command line: run the server and do the admin jobs that should not need the web UI."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from . import importer
from .auth import ROLES, create_user, get_user_by_username, password_problem, revoke_sessions, set_password
from .config import load_config
from .db import connect, get_setting, init_db
from .exporter import export_zip
from .pages import set_doc_types


def _open(cfg):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(cfg.db_path)
    init_db(conn)
    set_doc_types(cfg.doc_types, cfg.default_doc_type)
    return conn


def _ask_password(username: str) -> str:
    while True:
        password = getpass.getpass("New password: ")
        problem = password_problem(password, username)
        if problem:
            print(problem, file=sys.stderr)
            continue
        if getpass.getpass("Repeat password: ") == password:
            return password
        print("The two passwords do not match.", file=sys.stderr)


def cmd_run(args) -> int:
    from . import create_app

    app = create_app()
    if args.debug:
        app.run(host=args.host, port=args.port, debug=True)
        return 0
    from waitress import serve

    print(f"SOC Wiki listening on http://{args.host}:{args.port}  (data: {app.config['SOCWIKI'].data_dir})", flush=True)
    serve(app, host=args.host, port=args.port, threads=args.threads, ident=None)
    return 0


def cmd_create_user(args) -> int:
    conn = _open(load_config())
    try:
        create_user(
            conn, username=args.username, display_name=args.name or args.username,
            password=_ask_password(args.username), role=args.role,
        )  # fmt: skip
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    conn.execute("DELETE FROM settings WHERE key = 'setup_token'")
    conn.commit()
    print(f"Created {args.role} account “{args.username}”.")
    return 0


def cmd_reset_password(args) -> int:
    conn = _open(load_config())
    user = get_user_by_username(conn, args.username)
    if user is None:
        print(f"error: no account named {args.username}", file=sys.stderr)
        return 1
    set_password(conn, user["id"], _ask_password(user["username"]))
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
    conn.execute("DELETE FROM login_failures")  # stored hashed; clearing every lockout is harmless
    conn.execute("UPDATE users SET is_active = 1 WHERE id = ?", (user["id"],))
    conn.commit()
    print(f"Password for “{user['username']}” was reset; existing sessions were signed out.")
    return 0


def cmd_setup_token(_args) -> int:
    conn = _open(load_config())
    token = get_setting(conn, "setup_token")
    print(token if token else "Setup is already complete (an account exists, or the server has not started yet).")
    return 0


def cmd_import(args) -> int:
    cfg = load_config()
    conn = _open(cfg)
    user = None
    if args.user:
        user = get_user_by_username(conn, args.user)
        if user is None:
            print(f"error: no account named {args.user}", file=sys.stderr)
            return 1
    try:
        sources, skipped = importer.sources_from_path(Path(args.path), max_total=cfg.max_import_mb * 1024 * 1024)
        plan, blobs = importer.build_plan(
            conn, sources, skipped, parent=args.parent, on_conflict=args.on_conflict,
            default_type=args.type, review_interval_days=args.review_days,
        )  # fmt: skip
    except (importer.ImportProblem, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for doc in plan["docs"]:
        print(f"  {doc['action']:<9} /{doc['path']}   ({doc['source']})")
        for link in doc["unresolved"]:
            print(f"            unresolved link: {link}")
    for item in plan["skipped"]:
        print(f"  ignored   {item['source']}: {item['reason']}")
    counts = importer.plan_counts(plan)
    summary = ", ".join(f"{n} {name}" for name, n in counts.items() if n)
    if args.dry_run:
        print(f"Dry run, nothing written: {summary}; {len(plan['assets'])} attachments.")
        return 0
    result = importer.apply_plan(conn, cfg, plan, blobs.__getitem__, user)
    conn.commit()
    for problem in result["problems"]:
        print(f"  problem   {problem}", file=sys.stderr)
    print(f"Imported: {len(result['created'])} created, {len(result['updated'])} updated, "
          f"{result['skipped']} skipped, {result['unchanged']} unchanged.")
    return 0


def cmd_export(args) -> int:
    cfg = load_config()
    conn = _open(cfg)
    with open(args.output, "wb") as out:
        counts = export_zip(conn, cfg, out)
    print(f"Wrote {counts['pages']} pages and {counts['files']} attachments to {args.output}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="socwiki", description="SOC Wiki server and admin tool.")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="start the web server")
    run.add_argument("--host", default="127.0.0.1", help="address to bind (default: 127.0.0.1)")
    run.add_argument("--port", type=int, default=8080)
    run.add_argument("--threads", type=int, default=8)
    run.add_argument("--debug", action="store_true", help="development server with auto-reload (never in production)")
    run.set_defaults(func=cmd_run)

    user = sub.add_parser("create-user", help="create an account from the server console")
    user.add_argument("username")
    user.add_argument("--name", help="display name")
    user.add_argument("--role", choices=sorted(ROLES), default="admin")
    user.set_defaults(func=cmd_create_user)

    reset = sub.add_parser("reset-password", help="reset an account's password (also reactivates it)")
    reset.add_argument("username")
    reset.set_defaults(func=cmd_reset_password)

    token = sub.add_parser("setup-token", help="print the first-run setup token")
    token.set_defaults(func=cmd_setup_token)

    imp = sub.add_parser("import", help="import a folder, zip or file of markdown")
    imp.add_argument("path")
    imp.add_argument("--parent", default="", help="wiki path to import under, e.g. runbooks")
    imp.add_argument("--user", help="username recorded as the author")
    imp.add_argument("--on-conflict", choices=["skip", "update"], default="skip")
    imp.add_argument("--type", default=None, help="document type when a file does not say (default: the configured default)")
    imp.add_argument("--review-days", type=int, default=0, help="review cycle for imported pages (0 = none)")
    imp.add_argument("--dry-run", action="store_true", help="show what would happen without writing")
    imp.set_defaults(func=cmd_import)

    exp = sub.add_parser("export", help="export every page as markdown into a zip")
    exp.add_argument("output")
    exp.set_defaults(func=cmd_export)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

import re

import pytest

from conftest import PASSWORD, Session
from socwiki import create_app, importer
from socwiki.auth import create_user
from socwiki.config import DEFAULT_DOC_TYPES, Config, load_config, parse_doc_types
from socwiki.db import connect

CUSTOM_TYPES = (("hunt", "Hunt report"), ("runbook", "Runbook"), ("postmortem", "Postmortem"))


@pytest.fixture()
def custom_app(tmp_path):
    app = create_app(Config(data_dir=tmp_path / "data", doc_types=CUSTOM_TYPES, default_doc_type="hunt"))
    app.config["TESTING"] = True
    conn = connect(app.config["SOCWIKI"].db_path)
    create_user(conn, username="erin", display_name="Erin", password=PASSWORD, role="editor")
    conn.execute("DELETE FROM settings WHERE key = 'setup_token'")
    conn.commit()
    conn.close()
    return app


def test_parse_doc_types():
    assert parse_doc_types("") == DEFAULT_DOC_TYPES
    assert parse_doc_types(" postmortem , Change-Request=Change request,kb=KB ") == (
        ("postmortem", "Postmortem"),
        ("change-request", "Change request"),
        ("kb", "KB"),
    )
    too_many = ",".join(f"t{i}" for i in range(17))
    for bad in ("Bad Key", "a=", "x,x", "-lead", ",", "k=" + "x" * 41, too_many):
        with pytest.raises(ValueError):
            parse_doc_types(bad)


def test_load_config_reads_and_validates_doc_types(monkeypatch):
    monkeypatch.setenv("SOCWIKI_DOC_TYPES", "runbook, postmortem=Post-incident review")
    monkeypatch.delenv("SOCWIKI_DEFAULT_DOC_TYPE", raising=False)
    cfg = load_config()
    assert cfg.doc_types == (("runbook", "Runbook"), ("postmortem", "Post-incident review"))
    assert cfg.default_doc_type == "runbook"  # no "kb" in the list: the first type is the default

    monkeypatch.setenv("SOCWIKI_DEFAULT_DOC_TYPE", "Postmortem")
    assert load_config().default_doc_type == "postmortem"

    monkeypatch.setenv("SOCWIKI_DEFAULT_DOC_TYPE", "nope")
    with pytest.raises(SystemExit):
        load_config()
    monkeypatch.setenv("SOCWIKI_DOC_TYPES", "Bad Key")
    with pytest.raises(SystemExit):
        load_config()


def test_custom_types_drive_the_editor_badges_and_search(custom_app):
    session = Session(custom_app, "erin")
    editor = session.get("/new?template=blank").get_data(as_text=True)
    assert re.search(r'<option value="hunt"\s+selected>Hunt report</option>', editor)
    assert '<option value="kb"' not in editor and '<option value="playbook"' not in editor

    session.post("/new", {"path": "hunts/beaconing", "title": "Beaconing hunt", "body": "x", "doc_type": "postmortem"})
    session.post("/new", {"path": "kb/legacy", "title": "Legacy page", "body": "x", "doc_type": "kb"})
    conn = connect(custom_app.config["SOCWIKI"].db_path)
    stored = dict(conn.execute("SELECT path, doc_type FROM pages WHERE path IN ('hunts/beaconing', 'kb/legacy')"))
    conn.close()
    assert stored == {"hunts/beaconing": "postmortem", "kb/legacy": "hunt"}  # unknown type -> the default

    page = session.get("/w/hunts/beaconing").get_data(as_text=True)
    assert '<span class="badge hue-2">Postmortem</span>' in page  # third type -> third colour slot
    hit = session.get("/api/search?q=beaconing").get_json()["results"][0]
    assert (hit["type"], hit["type_key"], hit["hue"]) == ("Postmortem", "postmortem", 2)


def test_importer_maps_front_matter_to_configured_types(custom_app):
    conn = connect(custom_app.config["SOCWIKI"].db_path)
    sources, skipped = importer.sources_from_uploads(
        [
            ("a.md", b"---\ntype: Hunt Report\n---\n# A\n"),        # a configured label
            ("b.md", b"---\ntype: alert runbook\n---\n# B\n"),      # a built-in alias of a configured key
            ("c.md", b"---\ntype: playbook\n---\n# C\n"),           # not configured here
        ],
        max_total=1_000_000,
    )
    plan, _ = importer.build_plan(conn, sources, skipped)
    conn.close()
    assert {d["source"]: d["doc_type"] for d in plan["docs"]} == {"a.md": "hunt", "b.md": "runbook", "c.md": None}
    assert plan["options"]["default_type"] == "hunt"

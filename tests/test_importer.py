import io
import zipfile

import pytest

from socwiki import importer, pages
from socwiki.exporter import export_zip

MB = 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def plan_for(db, files, **options):
    sources, skipped = importer.sources_from_uploads(list(files.items()), max_total=50 * MB)
    return importer.build_plan(db, sources, skipped, **options)


def run(db, app, files, user, **options):
    plan, blobs = plan_for(db, files, **options)
    result = importer.apply_plan(db, app.config["SOCWIKI"], plan, blobs.__getitem__, user)
    db.commit()
    return plan, result


def zip_of(files: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_front_matter_title_and_hierarchy(db, app, users):
    files = {
        "sops/Runbooks/Phishing Triage.md": b"---\ntitle: Phishing triage\ntype: runbook\ntags: [phishing, 'MITRE:T1566']\n"
        b"owner: erin\nreview_interval_days: 90\nstatus: draft\n---\n# Phishing triage\n\nBody text.\n",
        "sops/Runbooks/README.md": b"# All runbooks\n\nIndex.\n",
        "sops/notes/no_heading-file.md": b"Just text, no heading.\n",
        "sops/notes/thumbs.exe": b"MZ",
    }
    plan, result = run(db, app, files, users["admin"], parent="imported", default_type="guide")
    assert sorted(result["created"]) == ["imported/notes/no-heading-file", "imported/runbooks", "imported/runbooks/phishing-triage"]
    assert plan["skipped"] == [{"source": "sops/notes/thumbs.exe", "reason": "not markdown or a supported attachment type"}]

    page = pages.get_page(db, "imported/runbooks/phishing-triage")
    assert page["title"] == "Phishing triage" and page["body"] == "Body text.\n"  # the H1 is not repeated
    assert page["doc_type"] == "runbook" and page["status"] == "draft" and page["owner_username"] == "erin"
    assert page["review_interval_days"] == 90 and pages.get_tags(db, page["id"]) == ["mitre:t1566", "phishing"]

    index = pages.get_page(db, "imported/runbooks")  # README.md became the folder's own page
    assert index["title"] == "All runbooks" and index["doc_type"] == "guide"
    assert pages.get_page(db, "imported/notes/no-heading-file")["title"] == "No heading file"
    assert index["owner_username"] == "admin"  # no owner in the file: the importer owns it


def test_links_between_documents_and_images_are_rewritten(db, app, users):
    files = {
        "a/one.md": b"# One\n\nSee [two](../b/two.md#Step%201), [dir](../b/), [web](https://x.test/y.md), "
        b"[missing](gone.md) and ![shot](img/s%20hot.png).\n\n<img src=\"img/s hot.png\" width=\"40\">\n\n"
        b"[ref]: ../b/two.md\n\n```\n[not a link](../b/two.md)\n```\n",
        "b/two.md": b"# Two\n\nBack to [one](/a/one.md).\n",
        "b/README.md": b"# B index\n",
        "a/img/s hot.png": PNG,
        "a/img/unused.png": PNG + b"x",
    }
    plan, result = run(db, app, files, users["erin"])
    assert plan["unused_assets"] == 1 and len(plan["assets"]) == 1
    doc = next(d for d in plan["docs"] if d["source"] == "a/one.md")
    assert doc["unresolved"] == ["gone.md"]

    one = pages.get_page(db, "a/one")["body"]
    assert "[two](/w/b/two#step-1)" in one and "[dir](/w/b)" in one
    assert "[web](https://x.test/y.md)" in one and "[missing](gone.md)" in one
    assert "![shot](/files/1/s_hot.png)" in one and '<img src="/files/1/s_hot.png" width="40">' in one
    assert "[ref]: /w/b/two" in one
    assert "[not a link](../b/two.md)" in one  # code blocks are left exactly as written
    assert "[one](/w/a/one)" in pages.get_page(db, "b/two")["body"]
    assert {b["path"] for b in pages.backlinks(db, "b/two")} == {"a/one"}

    stored = db.execute("SELECT * FROM attachments").fetchall()
    assert len(stored) == 1 and stored[0]["filename"] == "s_hot.png" and stored[0]["mime"] == "image/png"


def test_reimport_is_idempotent_and_conflict_policy_is_respected(db, app, users):
    files = {"kb/a.md": b"# A\n\n![i](../img/i.png)\n\nv1\n", "img/i.png": PNG}
    run(db, app, files, users["erin"])
    plan, _ = plan_for(db, files, on_conflict="update")
    assert [d["action"] for d in plan["docs"]] == ["unchanged"] and plan["assets"] == []

    changed = {**files, "kb/a.md": b"# A\n\n![i](../img/i.png)\n\nv2\n"}
    plan, result = run(db, app, changed, users["erin"])  # default policy: leave existing pages alone
    assert [d["action"] for d in plan["docs"]] == ["skip"] and result["skipped"] == 1
    assert "v1" in pages.get_page(db, "kb/a")["body"]

    plan, result = run(db, app, changed, users["erin"], on_conflict="update")
    assert result["updated"] == ["kb/a"]
    page = pages.get_page(db, "kb/a")
    assert "v2" in page["body"] and page["rev"] == 2
    assert db.execute("SELECT COUNT(*) FROM attachments").fetchone()[0] == 1  # same image is not stored twice


def test_zip_input_and_unsafe_member_names(db, app, users):
    archive = zip_of(
        {
            "docs/ok.md": "# OK\n",
            "docs/../../escape.md": "# Escape\n",
            "/abs/also.md": "# Abs\n",
            "docs/.hidden/secret.md": "# Hidden\n",
            "__MACOSX/docs/._ok.md": "junk",
        }
    )
    plan, result = run(db, app, {"upload.zip": archive}, users["erin"], parent="z")
    assert sorted(result["created"]) == ["z/abs/also", "z/docs/ok"]  # traversal and hidden entries are dropped


def test_zip_bomb_and_size_limits():
    bomb = zip_of({"big.md": b"A" * (3 * MB)})
    assert len(bomb) < MB // 10
    with pytest.raises(importer.ImportProblem):
        importer.sources_from_uploads([("bomb.zip", bomb)], max_total=1 * MB)
    with pytest.raises(importer.ImportProblem):
        importer.sources_from_uploads([("not.zip", b"this is not a zip")], max_total=MB)


def test_nothing_to_import_is_reported(db):
    with pytest.raises(importer.ImportProblem):
        plan_for(db, {"picture.png": PNG})


def test_encodings_and_duplicate_targets(db, app, users):
    files = {
        "win.md": "# Café notes\n\nnaïve\n".encode("cp1252"),
        "bom.md": b"\xef\xbb\xbf# With BOM\n",
        "Same Name.md": b"one\n",
        "same-name.md": b"two\n",
    }
    plan, result = run(db, app, files, users["erin"], parent="enc")
    assert pages.get_page(db, "enc/win")["title"] == "Café notes"
    assert pages.get_page(db, "enc/bom")["title"] == "With BOM"
    assert {"enc/same-name", "enc/same-name-2"} <= set(result["created"])


def test_staging_is_bound_to_the_user_and_token_is_validated(db, app, users):
    cfg = app.config["SOCWIKI"]
    plan, blobs = plan_for(db, {"a.md": b"# A\n\n![i](i.png)\n", "i.png": PNG})
    token = importer.stage_plan(cfg, plan, blobs, users["erin"]["id"])
    assert importer.load_plan(cfg, token, users["erin"]["id"])["docs"][0]["path"] == "a"
    assert importer.staged_blob_reader(cfg, token)(0) == PNG
    with pytest.raises(importer.ImportProblem):
        importer.load_plan(cfg, token, users["admin"]["id"])
    for bad in ("../../etc", "short", "a/b" * 8):
        with pytest.raises(importer.ImportProblem):
            importer.load_plan(cfg, bad, users["erin"]["id"])
    importer.discard_plan(cfg, token)
    with pytest.raises(importer.ImportProblem):
        importer.load_plan(cfg, token, users["erin"]["id"])


def test_export_round_trips_through_import(db, app, users, tmp_path):
    files = {
        "runbooks/a.md": b"---\ntitle: Alpha\ntype: runbook\ntags: [x]\nreview_interval_days: 30\n---\n\n![i](../img/i.png) [b](b.md)\n",
        "runbooks/b.md": b"# Beta\n",
        "img/i.png": PNG,
    }
    run(db, app, files, users["erin"], parent="src")
    buffer = io.BytesIO()
    counts = export_zip(db, app.config["SOCWIKI"], buffer)
    assert counts["files"] == 1 and counts["pages"] >= 2
    names = zipfile.ZipFile(io.BytesIO(buffer.getvalue())).namelist()
    assert "src/runbooks/a.md" in names and "_files/1/i.png" in names
    exported = zipfile.ZipFile(io.BytesIO(buffer.getvalue())).read("src/runbooks/a.md").decode()
    assert "title: Alpha" in exported and "type: runbook" in exported and "](../../_files/1/i.png)" in exported

    # Importing the export somewhere else reproduces the pages, metadata and image.
    _, result = run(db, app, {"export.zip": buffer.getvalue()}, users["admin"], parent="copy")
    assert "copy/src/runbooks/a" in result["created"]
    copy = pages.get_page(db, "copy/src/runbooks/a")
    assert copy["title"] == "Alpha" and copy["doc_type"] == "runbook" and copy["review_interval_days"] == 30
    assert copy["owner_username"] == "erin" and "![i](/files/1/i.png)" in copy["body"]

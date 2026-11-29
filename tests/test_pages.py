import pytest

from socwiki import pages
from socwiki.util import add_days, utcnow


@pytest.fixture()
def author(users):
    return users["erin"]


def make(db, author, path, title, body="text", **kwargs):
    page_id = pages.create_page(db, path=path, title=title, body=body, author=author, **kwargs)
    return pages.get_page_by_id(db, page_id)


def update(db, page, author, **changes):
    fields = {
        "title": page["title"], "body": page["body"], "doc_type": page["doc_type"], "status": page["status"],
        "tags": pages.get_tags(db, page["id"]), "owner_id": page["owner_id"],
        "review_interval_days": page["review_interval_days"],
    }  # fmt: skip
    fields.update(changes)
    return pages.update_page(db, page, author=author, **fields)


def test_seeded_templates_and_home_exist(db):
    assert pages.get_page(db, "home") is not None
    templates = pages.list_templates(db)
    assert {t["path"] for t in templates} >= {"templates/alert-runbook", "templates/incident-response-playbook"}
    assert all(t["description"] for t in templates)


def test_create_normalizes_and_refuses_duplicates(db, author):
    page = make(db, author, "/Runbooks/Phishing Triage/", "  Phishing   triage ", "body\r\nline  \n\n\n")
    assert page["path"] == "runbooks/phishing-triage" and page["title"] == "Phishing triage"
    assert page["body"] == "body\nline\n" and page["rev"] == 1
    with pytest.raises(pages.PageExists):
        make(db, author, "runbooks/phishing-triage", "Again")
    with pytest.raises(pages.PageError):
        make(db, author, "x/y", "   ")


def test_edits_make_revisions_only_when_text_changes(db, author):
    page = make(db, author, "kb/a", "A", "one")
    assert update(db, page, author, body="two", comment="second") is True
    page = pages.get_page(db, "kb/a")
    assert page["rev"] == 2
    assert update(db, page, author, tags=["x"], status="draft") is False  # metadata only
    page = pages.get_page(db, "kb/a")
    assert page["rev"] == 2 and page["status"] == "draft" and pages.get_tags(db, page["id"]) == ["x"]
    assert [r["rev"] for r in pages.list_revisions(db, page["id"])] == [2, 1]


def test_concurrent_edit_is_detected(db, author):
    page = make(db, author, "kb/a", "A", "one")
    update(db, page, author, body="theirs")
    with pytest.raises(pages.EditConflict) as conflict:
        update(db, page, author, body="mine", base_rev=1)
    assert conflict.value.current["body"] == "theirs\n"
    assert pages.get_page(db, "kb/a")["body"] == "theirs\n"  # nothing was overwritten


def test_restore_revision_adds_a_new_version(db, author):
    page = make(db, author, "kb/a", "A", "one")
    update(db, page, author, body="two")
    assert pages.restore_revision(db, pages.get_page(db, "kb/a"), 1, author) is True
    page = pages.get_page(db, "kb/a")
    assert page["body"] == "one\n" and page["rev"] == 3


def test_move_takes_children_and_leaves_redirects(db, author):
    parent = make(db, author, "runbooks/phish", "Phish")
    make(db, author, "runbooks/phish/reported", "Reported")
    make(db, author, "kb/linker", "Linker", "see [x](/w/runbooks/phish/reported)")
    moved = pages.move_page(db, parent, "runbooks/email/phishing")
    assert dict(moved) == {
        "runbooks/phish": "runbooks/email/phishing",
        "runbooks/phish/reported": "runbooks/email/phishing/reported",
    }
    assert pages.get_page(db, "runbooks/phish") is None
    assert pages.get_redirect(db, "runbooks/phish/reported") == "runbooks/email/phishing/reported"
    # "What links here" still finds the page that linked to the old address.
    assert [b["path"] for b in pages.backlinks(db, "runbooks/email/phishing/reported")] == ["kb/linker"]
    # Moving again collapses the redirect chain instead of creating a hop.
    pages.move_page(db, pages.get_page(db, "runbooks/email/phishing"), "ir/phishing")
    assert pages.get_redirect(db, "runbooks/phish") == "ir/phishing"


def test_move_refuses_collisions_and_self_nesting(db, author):
    a = make(db, author, "a", "A")
    make(db, author, "a/child", "Child")
    make(db, author, "b", "B")
    with pytest.raises(pages.PageExists):
        pages.move_page(db, a, "b")
    with pytest.raises(pages.PageError):
        pages.move_page(db, a, "a/child/deeper")
    with pytest.raises(pages.PageError):
        pages.move_page(db, a, "a")
    assert pages.get_page(db, "a") is not None and pages.get_page(db, "a/child") is not None


def test_delete_restore_purge(db, author):
    page = make(db, author, "kb/gone", "Gone", "findme-token")
    pages.delete_page(db, page, author)
    assert pages.get_page(db, "kb/gone") is None and pages.search(db, "findme-token") == []
    make(db, author, "kb/gone", "Replacement")
    with pytest.raises(pages.PageExists):
        pages.restore_page(db, page["id"])
    pages.move_page(db, pages.get_page(db, "kb/gone"), "kb/replacement")
    pages.restore_page(db, page["id"])
    assert pages.get_page(db, "kb/gone")["title"] == "Gone"
    assert pages.get_redirect(db, "kb/gone") is None  # a real page is never shadowed by a redirect
    with pytest.raises(pages.PageError):
        pages.purge_page(db, page["id"])  # only trashed pages can be purged
    pages.delete_page(db, pages.get_page(db, "kb/gone"), author)
    pages.purge_page(db, page["id"])
    assert db.execute("SELECT COUNT(*) FROM revisions WHERE page_id = ?", (page["id"],)).fetchone()[0] == 0


def test_wikilinks_resolve_by_title_then_path(db, author):
    make(db, author, "runbooks/phishing/reported-email", "User-reported phishing email")
    make(db, author, "runbooks/phishing/sibling", "Sibling")
    resolve = pages.make_resolver(db, "runbooks/phishing/reported-email")
    assert resolve("user-reported PHISHING email") == ("/w/runbooks/phishing/reported-email", True, "User-reported phishing email")
    assert resolve("sibling#Step One")[0] == "/w/runbooks/phishing/sibling#step-one"
    assert resolve("/runbooks/phishing/sibling")[1] is True
    href, exists, label = resolve("Brand New Page")
    assert not exists and label == "Brand New Page" and href.startswith("/new?path=runbooks/phishing/brand-new-page")
    assert resolve("#local")[0] == "#local"


def test_search_ranking_stemming_filters(db, author, users):
    make(db, author, "runbooks/isolate", "Isolating a host", "Use the EDR to isolate the endpoint.", doc_type="runbook", tags=["edr", "mitre:t1486"])
    make(db, author, "kb/misc", "Miscellaneous", "This mentions isolation once. Event 4625 and CVE-2024-3400.", owner_id=users["erin"]["id"])
    make(db, author, "kb/old", "Isolation (old)", "isolation isolation", status="deprecated")
    paths = [r["path"] for r in pages.search(db, "isolation")]
    assert paths[0] == "runbooks/isolate" and paths[-1] == "kb/old"  # title match first, deprecated last
    assert [r["path"] for r in pages.search(db, "4625")] == ["kb/misc"]
    assert [r["path"] for r in pages.search(db, "CVE-2024-3400")] == ["kb/misc"]
    assert [r["path"] for r in pages.search(db, '"isolate the endpoint"')] == ["runbooks/isolate"]
    assert [r["path"] for r in pages.search(db, "type:runbook isol")] == ["runbooks/isolate"]
    assert [r["path"] for r in pages.search(db, "tag:mitre:t1486")] == ["runbooks/isolate"]
    assert [r["path"] for r in pages.search(db, "owner:erin event")] == ["kb/misc"]
    assert [r["path"] for r in pages.search(db, "isolate zzzznotaword")] != []  # falls back to any-word
    hit = pages.search(db, "endpoint")[0]
    assert ("endpoint", True) in hit["snippet"]


@pytest.mark.parametrize("query", ['"', '""', "AND", "NEAR(", "a OR", "*", "title:", "x AND NOT y", "(((", "-", "^boost", "col:"])
def test_search_survives_hostile_queries(db, author, query):
    make(db, author, "kb/a", "A", "text")
    assert isinstance(pages.search(db, query), list)


def test_review_cycle(db, author):
    page = make(db, author, "sop/a", "A", review_interval_days=90)
    assert page["review_due"] == add_days(utcnow(), 90)
    assert pages.review_state(page)["overdue"] is False and pages.needs_review(db) == []
    db.execute("UPDATE pages SET review_due = '2020-01-01' WHERE id = ?", (page["id"],))
    page = pages.get_page(db, "sop/a")
    assert pages.review_state(page)["overdue"] is True
    assert [p["path"] for p in pages.needs_review(db)] == ["sop/a"]
    pages.mark_reviewed(db, page, author)
    page = pages.get_page(db, "sop/a")
    assert page["review_due"] == add_days(utcnow(), 90) and page["reviewer_name"] == "Erin"
    assert pages.needs_review(db) == []
    update(db, page, author, status="deprecated")
    assert pages.review_state(pages.get_page(db, "sop/a")) is None  # deprecated pages are not chased


def test_tree_includes_implied_folders(db, author):
    make(db, author, "runbooks/phishing/reported", "Reported")
    make(db, author, "runbooks", "All runbooks")
    tree = pages.build_tree(db)
    runbooks = tree.get("runbooks")
    assert runbooks.is_page and runbooks.label == "All runbooks" and runbooks.count == 2
    phishing = tree.get("runbooks/phishing")
    assert not phishing.is_page and phishing.label == "Phishing" and phishing.count == 1
    assert tree.roots[-1].path == "templates"  # templates sort last

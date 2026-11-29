import re

import pytest

from socwiki import create_app, pages
from socwiki.auth import create_user
from socwiki.config import DEFAULT_DOC_TYPES, Config
from socwiki.db import connect, get_setting

PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def default_doc_types():
    """Document types are process-wide; put the built-in set back after every test."""
    yield
    pages.set_doc_types(DEFAULT_DOC_TYPES, "kb")


@pytest.fixture()
def app(tmp_path):
    app = create_app(Config(data_dir=tmp_path / "data"))
    app.config["TESTING"] = True
    return app


@pytest.fixture()
def db(app):
    conn = connect(app.config["SOCWIKI"].db_path)
    yield conn
    conn.close()


@pytest.fixture()
def setup_token(db):
    return get_setting(db, "setup_token")


@pytest.fixture()
def users(db):
    """admin / erin (editor) / vic (viewer); returns {username: row}."""
    for name, role in (("admin", "admin"), ("erin", "editor"), ("vic", "viewer")):
        create_user(db, username=name, display_name=name.title(), password=PASSWORD, role=role)
    db.execute("DELETE FROM settings WHERE key = 'setup_token'")
    db.commit()
    return {r["username"]: r for r in db.execute("SELECT * FROM users")}


def csrf_of(response) -> str:
    match = re.search(r'name="csrf-token" content="([^"]+)"', response.get_data(as_text=True))
    assert match, "page has no CSRF token"
    return match.group(1)


class Session:
    """A test client plus the CSRF token for its session."""

    def __init__(self, app, username=None):
        self.client = app.test_client()
        self.token = csrf_of(self.client.get("/login", follow_redirects=True))
        if username:
            response = self.post("/login", {"username": username, "password": PASSWORD})
            assert response.status_code == 303, response.get_data(as_text=True)
            self.token = csrf_of(self.client.get("/account"))

    def get(self, url, **kwargs):
        return self.client.get(url, **kwargs)

    def post(self, url, data=None, **kwargs):
        data = dict(data or {})
        data.setdefault("csrf_token", self.token)
        return self.client.post(url, data=data, **kwargs)


@pytest.fixture()
def as_admin(app, users):
    return Session(app, "admin")


@pytest.fixture()
def as_editor(app, users):
    return Session(app, "erin")


@pytest.fixture()
def as_viewer(app, users):
    return Session(app, "vic")


@pytest.fixture()
def anonymous(app, users):
    return Session(app)

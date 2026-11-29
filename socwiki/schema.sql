-- SOC Wiki schema (version 1). Timestamps are ISO-8601 UTC strings.

CREATE TABLE users (
  id                    INTEGER PRIMARY KEY,
  username              TEXT NOT NULL UNIQUE COLLATE NOCASE,
  display_name          TEXT NOT NULL,
  password_hash         TEXT NOT NULL,
  role                  TEXT NOT NULL CHECK (role IN ('admin', 'editor', 'viewer')),
  is_active             INTEGER NOT NULL DEFAULT 1,
  must_change_password  INTEGER NOT NULL DEFAULT 0,
  created_at            TEXT NOT NULL,
  last_login_at         TEXT
);

-- Server-side sessions: the cookie holds a random token, we store only its hash,
-- so sessions can be revoked and a database leak does not leak live sessions.
CREATE TABLE sessions (
  token_hash    TEXT PRIMARY KEY,
  user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at    TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  ip            TEXT,
  user_agent    TEXT
) WITHOUT ROWID;

CREATE TABLE login_failures (
  username  TEXT NOT NULL COLLATE NOCASE,
  ip        TEXT,
  ts        TEXT NOT NULL
);
CREATE INDEX login_failures_user ON login_failures(username, ts);

CREATE TABLE pages (
  id                    INTEGER PRIMARY KEY,
  path                  TEXT NOT NULL,
  title                 TEXT NOT NULL,
  body                  TEXT NOT NULL DEFAULT '',
  doc_type              TEXT NOT NULL DEFAULT 'kb',
  status                TEXT NOT NULL DEFAULT 'active',
  owner_id              INTEGER REFERENCES users(id) ON DELETE SET NULL,
  rev                   INTEGER NOT NULL DEFAULT 1,
  created_by            INTEGER REFERENCES users(id) ON DELETE SET NULL,
  created_at            TEXT NOT NULL,
  updated_by            INTEGER REFERENCES users(id) ON DELETE SET NULL,
  updated_by_name       TEXT NOT NULL DEFAULT '',
  updated_at            TEXT NOT NULL,
  review_interval_days  INTEGER,
  last_reviewed_at      TEXT,
  last_reviewed_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
  review_due            TEXT,          -- YYYY-MM-DD, NULL when the page has no review cycle
  deleted_at            TEXT,
  deleted_by            INTEGER REFERENCES users(id) ON DELETE SET NULL
);
-- A path is unique among live pages; deleted pages keep theirs so they can be restored.
CREATE UNIQUE INDEX pages_live_path ON pages(path) WHERE deleted_at IS NULL;
CREATE INDEX pages_review_due ON pages(review_due) WHERE deleted_at IS NULL;

CREATE TABLE revisions (
  id           INTEGER PRIMARY KEY,
  page_id      INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
  rev          INTEGER NOT NULL,
  title        TEXT NOT NULL,
  body         TEXT NOT NULL,
  author_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
  author_name  TEXT NOT NULL,
  comment      TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL,
  UNIQUE (page_id, rev)
);

CREATE TABLE page_tags (
  page_id  INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
  tag      TEXT NOT NULL,
  PRIMARY KEY (page_id, tag)
) WITHOUT ROWID;
CREATE INDEX page_tags_tag ON page_tags(tag);

-- Outgoing internal links, resolved to wiki paths when the page is saved ("what links here").
CREATE TABLE page_links (
  from_id  INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
  to_path  TEXT NOT NULL,
  PRIMARY KEY (from_id, to_path)
) WITHOUT ROWID;
CREATE INDEX page_links_to ON page_links(to_path);

-- Left behind when a page moves, so links in tickets / SIEM alerts keep working.
CREATE TABLE redirects (
  old_path    TEXT PRIMARY KEY,
  new_path    TEXT NOT NULL,
  created_at  TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE attachments (
  id           INTEGER PRIMARY KEY,
  page_id      INTEGER REFERENCES pages(id) ON DELETE SET NULL,
  filename     TEXT NOT NULL,
  mime         TEXT NOT NULL,
  size         INTEGER NOT NULL,
  sha256       TEXT NOT NULL,
  uploaded_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
  uploaded_at  TEXT NOT NULL
);
CREATE INDEX attachments_sha ON attachments(sha256);

CREATE TABLE audit_log (
  id        INTEGER PRIMARY KEY,
  ts        TEXT NOT NULL,
  user_id   INTEGER,
  username  TEXT,
  action    TEXT NOT NULL,
  target    TEXT,
  detail    TEXT,
  ip        TEXT
);
CREATE INDEX audit_log_ts ON audit_log(ts);

CREATE TABLE settings (
  key    TEXT PRIMARY KEY,
  value  TEXT NOT NULL
) WITHOUT ROWID;

-- Full-text index; rowid = pages.id. Maintained by socwiki.pages.index_page().
CREATE VIRTUAL TABLE pages_fts USING fts5(
  title, path, tags, body,
  tokenize = 'unicode61 remove_diacritics 2'
);

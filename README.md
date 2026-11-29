# SOC Wiki

[![tests](https://github.com/arviiyer/soc-wiki/actions/workflows/tests.yml/badge.svg)](https://github.com/arviiyer/soc-wiki/actions/workflows/tests.yml)

A self-hosted, markdown-first knowledge base for security operations teams: alert
runbooks, incident response playbooks, SOPs and how-to guides, written by the analysts
who use them.

It runs as one small Python service with a SQLite file. Nothing is loaded from the
internet at runtime (no CDNs, web fonts or analytics), so it also works on isolated networks.

![A phishing runbook in SOC Wiki: owner, review date, tags, a triage table and an outline of the page](docs/screenshots/runbook.png)

## Why another wiki

General-purpose wikis treat a runbook like any other page. SOC Wiki is built around how a
security team actually uses its documentation:

- **Find the runbook for an alert fast.** Results appear as you type, from any page
  (press `/`). Titles outrank body text, and identifiers such as `4625`, `CVE-2024-3400`
  or `T1059.001` match exactly. Narrow with `type:runbook`, `tag:mitre:t1566`,
  `owner:alice` or `status:deprecated`.
- **Work the alert from the page.** Tickable checklists, callouts (`> [!WARNING]`), and
  highlighted queries with a copy button for KQL, SPL, PowerShell, Bash, Python,
  YAML/Sigma, YARA, SQL, JSON and more. Other languages are shown as plain text.
- **Keep pages from going stale.** Every page can have an owner and a review cycle.
  Overdue pages carry a banner and stay on the *Needs review* list until someone checks
  them and presses *Mark as reviewed*.
- **Links that survive.** Moving or renaming a page leaves a redirect, so links pasted
  into tickets and SIEM alert descriptions keep working.
- **Start from a template.** Alert runbook, incident response playbook, SOP, KB article
  and how-to guide. Templates are ordinary pages, so the team edits them and adds its own.
- **Bring what you already have.** Import markdown files, a folder or a zip. Folders
  become sections, links between documents and their images are rewritten, and YAML
  front matter becomes title, type, tags and owner. You see exactly what will be created
  before anything is saved.
- **Every change is kept.** Full history with diffs and restore. Two people editing the
  same page get a conflict notice instead of overwriting each other, and the editor keeps
  a local draft if a tab closes or a session expires.
- **Accounts and audit.** Viewer, editor and admin roles, and an audit log of sign-ins,
  edits, imports and exports. Deleted pages go to a trash that only admins can empty.
- **No lock-in.** Any page downloads as markdown, and an admin can export the whole wiki
  as a zip of markdown files with front matter, which the importer reads back.

| Home page, dark theme | Search results |
|---|---|
| ![Home page with sections, recent changes and pages due for review](docs/screenshots/home.png) | ![Search results with highlighted matches and document types](docs/screenshots/search.png) |

## Quick start

Requires Python 3.11 or newer.

```bash
git clone https://github.com/arviiyer/soc-wiki.git
cd soc-wiki
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/socwiki run
```

On first start the server prints a **setup token**. Open <http://127.0.0.1:8080>, enter
the token and create the first administrator. The token proves you control the server, so
nobody else on the network can claim a fresh install.

To see it with content, import the sample documents:

```bash
.venv/bin/socwiki import examples/sample-sops --user YOUR_USERNAME
```

Then add colleagues under **Users** in the account menu. Each gets a temporary password
and chooses their own at first sign-in.

### Docker

```bash
docker compose up -d --build
docker compose logs wiki        # shows the setup token on first start
```

## Configuration

Set with environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `SOCWIKI_DATA_DIR` | `./data` | Database and attachments. **Back this up.** |
| `SOCWIKI_SITE_NAME` | `SOC Wiki` | Name shown in the header |
| `SOCWIKI_DOC_TYPES` | the six built-in types | Document types, in menu order (see below) |
| `SOCWIKI_DEFAULT_DOC_TYPE` | `kb` | Type for new pages and for imports that don't say |
| `SOCWIKI_SECURE_COOKIES` | `0` | Set to `1` when served over HTTPS (also enables HSTS) |
| `SOCWIKI_PROXY_HOPS` | `0` | Number of reverse proxies in front, so client IPs in the audit log are real |
| `SOCWIKI_SESSION_HOURS` | `12` | Idle time before a session expires |
| `SOCWIKI_MAX_UPLOAD_MB` | `25` | Largest single attachment |
| `SOCWIKI_MAX_IMPORT_MB` | `200` | Largest single import |

### Document types

The built-in types (runbook, playbook, SOP, KB article, guide, reference) suit a SOC.
Any team can define its own as comma-separated `key=Label` pairs:

```bash
SOCWIKI_DOC_TYPES="runbook=Runbook, hunt=Hunt report, postmortem=Postmortem, kb=KB article"
SOCWIKI_DEFAULT_DOC_TYPE=kb
```

Keys are lowercase letters, digits and dashes; a key without a label gets one made from
its name. Badge colours follow the order of the list. A page whose type is later removed
keeps it, shown in grey, until someone edits the page and picks a new one.

## Importing existing documents

In the browser, use **Import** in the sidebar. From the server, for a large or repeated
import:

```bash
socwiki import /path/to/docs --parent runbooks --user alice --dry-run   # show what would happen
socwiki import /path/to/docs --parent runbooks --user alice
socwiki import /path/to/docs --parent runbooks --user alice --on-conflict update   # re-sync later
```

How files map to pages:

| In the files | In the wiki |
|---|---|
| `phishing/Triage Steps.md` | page at `phishing/triage-steps` |
| `phishing/README.md` or `index.md` | the page for `phishing` itself |
| First `# Heading` | page title (when front matter has none) |
| `[text](../other/doc.md#section)` | link to that page and section |
| `![x](images/shot.png)` | the image is stored as an attachment |

Optional front matter at the top of a file:

```yaml
---
title: User-reported phishing email
type: runbook            # a configured type key or label
tags: [phishing, "mitre:t1566"]
owner: alice             # a wiki username
status: active           # active | draft | deprecated
review_interval_days: 180
---
```

Running the same import again with `--on-conflict update` only adds new versions for
documents whose text actually changed. Word documents can be converted first with
`pandoc -t gfm file.docx -o file.md`.

## Deploying

`socwiki run` uses a production WSGI server (waitress) and listens on `127.0.0.1:8080`.
Put a TLS-terminating reverse proxy (nginx, Caddy, IIS/ARR or your load balancer) in front,
and set `SOCWIKI_SECURE_COOKIES=1` and `SOCWIKI_PROXY_HOPS=1`. Don't expose it over plain
HTTP beyond your own machine: passwords and session cookies would cross the network in
the clear.

**Backup:** everything lives in the data directory: `wiki.db` and `files/`. For a
consistent copy while the service is running:

```bash
sqlite3 data/wiki.db ".backup 'backup/wiki.db'" && cp -r data/files backup/
```

**Restore:** stop the service, put both back, start it.

## Security

- Every page, attachment and API call requires a signed-in user. Only the sign-in page,
  first-run setup and `/healthz` are public.
- Page content is treated as untrusted input. Rendered markdown passes through an
  allow-list HTML sanitizer, and a strict Content-Security-Policy forbids inline script
  and style, so a page cannot run code in a colleague's browser or imitate the wiki's own
  interface.
- Attachments are limited to images, PDF, Office and text files, and are served with a
  sandboxing policy so an uploaded SVG cannot run script.
- Passwords are hashed with scrypt, sign-in is throttled, and sessions are stored
  server-side and end immediately when an account is deactivated or its password changes.
- Every state-changing request needs a CSRF token.
- Request bodies are size-limited before they are parsed, and code highlighting only uses
  lexers that are tested against hostile input, so a crafted page or request cannot stall
  the server.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Limitations

- **Single sign-on.** Accounts are local. Most organisations will want sign-in through
  their identity provider (OIDC or SAML); the account model was kept simple so this can be
  added.
- **Per-page permissions.** Every signed-in user can read every page.
- **Formal sign-off.** There is no approval workflow for documents that need recorded
  reviewer and approver signatures.
- Diagrams (Mermaid), page comments and email notifications for overdue reviews are not
  built yet.

## Command line

```bash
socwiki run [--host 127.0.0.1] [--port 8080]
socwiki create-user alice --role admin     # prompts for a password
socwiki reset-password alice               # also reactivates the account and clears lockouts
socwiki setup-token                        # print the first-run token again
socwiki import PATH [--parent P] [--user U] [--dry-run] [--on-conflict skip|update]
socwiki export backup.zip                  # every page as markdown
```

## Development

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/socwiki run --debug              # auto-reload; never use in production
```

| Path | What is there |
|---|---|
| `socwiki/markdown.py` | Markdown rendering and the HTML sanitizer |
| `socwiki/pages.py` | Pages, history, moves, search, review tracking, document types |
| `socwiki/importer.py`, `exporter.py` | Bulk markdown import and export |
| `socwiki/auth.py` | Accounts, sessions, CSRF, sign-in |
| `socwiki/views.py`, `admin.py` | Routes |
| `socwiki/schema.sql` | Database schema |
| `socwiki/seed/` | Starter templates and the home page |
| `socwiki/templates/`, `static/` | HTML, CSS and JavaScript, with no build step |
| `examples/sample-sops/` | Sample documents for trying the importer |

## License

[MIT](LICENSE)

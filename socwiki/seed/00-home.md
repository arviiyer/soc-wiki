---
path: home
title: Welcome
type: guide
---
This is the team's shared knowledge base: alert runbooks, incident response playbooks, SOPs and how-to guides. If you learned something on shift that the next analyst will need, write it down here.

## How this wiki works

- **Anyone on the team can write.** Press **New page**, pick a template, and save. You do not need permission to fix or improve someone else's page.
- **Everything is markdown, and every change is kept.** The page history shows who changed what, and any earlier version can be restored.
- **Pages live in a hierarchy**, like folders: `runbooks/phishing/user-reported-email`. Link pages to each other with `[[Page title]]`; a red link is a page nobody has written yet.
- **Pages have an owner and a review date.** If a page says it is overdue, read it, fix what is stale, and press **Mark as reviewed**.

## House rules

> [!CAUTION]
> Never put personal data, passwords, API keys or other secrets in a page. Reference the ticket or the vault entry instead.

- One alert, one runbook. Name it after the alert so search finds it.
- Write for the analyst at 3 a.m.: exact queries, exact clicks, clear escalation criteria.
- Out of date is worse than missing. Flag what you are unsure of, and mark superseded pages **Deprecated** rather than deleting them.

## Bring your existing documents

Already have SOPs in markdown? Use **Import** in the sidebar to upload files, a folder, or a zip. Folder structure becomes page structure, and links between the documents keep working.

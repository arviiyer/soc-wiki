# Security policy

## Reporting a vulnerability

Please report security problems privately rather than in a public issue. Use GitHub's
private vulnerability reporting: open this repository's **Security** tab and choose
**Report a vulnerability**.

Include what you found, how to reproduce it, and the version or commit you tested.
Reports are acknowledged as soon as possible, usually within a week, and you will be
credited in the fix unless you prefer not to be.

## Supported versions

Fixes land on the `main` branch and in the next release. Older releases are not patched.

## What is in scope

Anything that lets someone read, change or delete content they should not, run script
in another user's browser, take over an account or session, or read files on the server.

These are known limitations rather than vulnerabilities (see the README):

- Accounts are local; single sign-on is not built in yet.
- There are no per-page permissions: every signed-in user can read every page.
- The service is meant to run behind a TLS-terminating reverse proxy. Serving it over
  plain HTTP beyond localhost exposes passwords and session cookies.

---
title: Reading email headers
type: kb
tags: [email, phishing, how-to]
---
## Problem

You need to tell whether an email really came from who it claims to, and the visible *From* line cannot be trusted.

## Solution

1. Open the full headers (in the email security console: **View headers**).
2. Read `Authentication-Results` first:

| Check | Pass means | Fail usually means |
|---|---|---|
| **SPF** | The sending server is allowed to send for that domain | Spoofed sender, or a misconfigured legitimate service |
| **DKIM** | The message was signed by the domain and not altered | Forged or modified in transit |
| **DMARC** | SPF or DKIM passed *and* matches the visible From domain | The From line is not to be trusted |

3. Compare `From`, `Reply-To` and `Return-Path`. A reply-to on a free mail service, with a From at a company domain, is a strong sign of fraud.
4. Read the `Received` lines from the bottom up to see where the message really started.

## Why this happens

The *From* line is just text the sender chooses. SPF, DKIM and DMARC are the checks that tie it to a real domain.

## See also

- [User-reported phishing email](../runbooks/phishing/user-reported-email.md)

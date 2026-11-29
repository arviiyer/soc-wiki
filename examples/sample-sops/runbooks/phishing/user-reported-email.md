---
title: User-reported phishing email
type: runbook
tags: [phishing, email, "mitre:t1566"]
review_interval_days: 180
---
# User-reported phishing email

> [!NOTE]
> Sample document shipped with SOC Wiki. It shows what a runbook can look like; replace the specifics with your own environment's.

| Field | Value |
|---|---|
| **Alert name** | `Email reported by user as phishing` |
| **Source** | Report-phish button in the mail client, routed to the SOC queue |
| **Default severity** | Medium (High if a privileged or executive account clicked) |
| **MITRE ATT&CK** | T1566.001 Spearphishing Attachment, T1566.002 Spearphishing Link |
| **Target time to triage** | 30 minutes |

## What this alert means

A staff member thought an email looked suspicious and reported it. Most reports are spam or legitimate bulk mail, but this is also how most real credential-phishing campaigns against the organisation are first noticed, usually before any automated control fires.

## Triage checklist

- [ ] Open the reported message in the email security console, not in a mail client
- [ ] Check the sender, reply-to and return path (see [Reading email headers](../../kb/reading-email-headers.md))
- [ ] Does it contain a link or an attachment?
- [ ] How many other mailboxes received the same message?
- [ ] Did anyone click the link or open the attachment?

## Investigation

### 1. Find every recipient

```kql
EmailEvents
| where Timestamp > ago(7d)
| where SenderFromAddress == "<sender>" or Subject == "<subject>"
| summarize Recipients = dcount(RecipientEmailAddress), Delivered = countif(DeliveryAction == "Delivered") by SenderFromAddress, Subject
```

The same search in Splunk:

```spl
index=email sourcetype=o365:messagetrace sender="<sender>" earliest=-7d
| stats dc(recipient) as recipients, count by subject, status
```

### 2. Find who clicked

```kql
UrlClickEvents
| where Timestamp > ago(7d)
| where Url has "<domain>"
| project Timestamp, AccountUpn, Url, ActionType, IPAddress
```

### 3. Detonate, do not click

Submit links and attachments to the sandbox. Never open them on your workstation.

## Verdict

| Looks like | Evidence | Action |
|---|---|---|
| **Credential phishing** | Link leads to a login page that is not ours | Go to *Containment and response* |
| **Malware delivery** | Attachment or download is flagged by the sandbox | Containment, then open an incident |
| **Spam or marketing** | No credential request, no payload | Close as benign; block the sender if it is noisy |
| **Legitimate** | Known vendor or internal sender, expected content | Close; thank the reporter |

## Containment and response

1. Purge the message from every mailbox that received it.
2. Block the sender domain and the URL at the email gateway and the web proxy.
3. For each user who clicked: reset the password, revoke active sessions, and review sign-ins for the last 7 days.
4. If a clicked account shows an unfamiliar sign-in afterwards, follow [Impossible travel sign-in](../identity/impossible-travel-sign-in.md).

> [!WARNING]
> If a compromised account belongs to an executive or to someone who runs a critical system, tell the on-call IR lead before disabling it. Cutting off access mid-task can disrupt operations.

## Escalation

- **Escalate to:** on-call IR lead
- **Escalate when:** any credentials were entered, malware ran, more than 25 recipients, or an executive or privileged account is involved
- **Playbook:** [Ransomware](../../incident-response/ransomware.md) if the payload is a loader or encryption has started

## Known false positives

- Monthly security-awareness simulations: check the campaign calendar first
- HR and benefits enrolment mailings sent through third-party platforms

## Closing the ticket

Record the verdict, the number of recipients and clickers, what was blocked, and reply to the person who reported it.

---
path: templates/alert-runbook
title: Alert runbook
type: runbook
review_interval_days: 180
---
<!-- One runbook per alert or detection rule: what it means, how to triage it, and when to escalate. -->

| Field | Value |
|---|---|
| **Alert name** | _Exactly as it appears in the SIEM or EDR_ |
| **Source** | _Rule ID, EDR policy, email gateway…_ |
| **Default severity** | _Low / Medium / High / Critical_ |
| **MITRE ATT&CK** | _e.g. T1566.001 Spearphishing Attachment_ |
| **Target time to triage** | _e.g. 15 minutes_ |

## What this alert means

<!-- Two or three sentences: what triggered it, why we care, what an attacker would be doing. -->

## Triage checklist

<!-- The first five minutes: yes/no questions an analyst can answer quickly. -->

- [ ] Is the affected asset business-critical, or does it hold sensitive data?
- [ ] Does this match a known false-positive pattern (see below)?
- [ ] Are there related alerts for the same user or host in the last 24 hours?

## Investigation

### 1. Scope the activity

<!-- Paste the exact query. Tag the language (kql, spl, sql, powershell…) to get highlighting and a copy button. -->

```kql
// Replace with the real query
SecurityEvent
| where TimeGenerated > ago(24h)
| where Account == "<user>"
```

### 2. Next step

## Verdict

| Looks like | Evidence | Action |
|---|---|---|
| **True positive** | | Go to *Containment and response* |
| **Benign, expected activity** | | Close as benign and record why |
| **False positive** | | Close, and request tuning if it keeps recurring |

## Containment and response

1. First action

## Escalation

- **Escalate to:** _on-call IR lead, Tier 2, privacy officer…_
- **Escalate when:** _the criteria that make this more than a routine alert_
- **How:** _page, phone bridge, ticket queue_

## Known false positives

- _Pattern, and how to recognise it_

## Closing the ticket

<!-- What must be recorded before the ticket can be closed. -->

## References

- _Vendor documentation, related runbooks, past incidents_

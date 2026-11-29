---
title: Impossible travel sign-in
type: runbook
tags: [identity, account-compromise, "mitre:t1078"]
review_interval_days: 180
---
> [!NOTE]
> Sample document shipped with SOC Wiki. Replace the specifics with your own environment's.

| Field | Value |
|---|---|
| **Alert name** | `Atypical travel` / `Impossible travel activity` |
| **Source** | Identity provider risk detections |
| **Default severity** | Medium |
| **MITRE ATT&CK** | T1078 Valid Accounts |
| **Target time to triage** | 30 minutes |

## What this alert means

The same account signed in from two places too far apart to travel between in the time available. Either the user is on a VPN or mobile network that makes them appear somewhere else, or someone else has their credentials.

## Triage checklist

- [ ] Is one of the locations a known corporate VPN, cloud proxy or mobile carrier exit?
- [ ] Did both sign-ins pass MFA? With which method?
- [ ] Is the device for the unusual sign-in registered and compliant?
- [ ] Did the user recently report a phishing email, or click one? (See [User-reported phishing email](../phishing/user-reported-email.md).)

## Investigation

### 1. Pull the sign-in history

```kql
SigninLogs
| where TimeGenerated > ago(7d)
| where UserPrincipalName == "<user>"
| project TimeGenerated, IPAddress, Location, AppDisplayName, DeviceDetail, AuthenticationRequirement, ResultType
| order by TimeGenerated desc
```

### 2. Look for what an attacker does next

- New inbox rules, especially forwarding or delete rules
- New MFA methods registered
- Mail or file access in bulk
- Sign-ins to applications the user never uses

## Verdict

| Looks like | Evidence | Action |
|---|---|---|
| **Compromised account** | Unfamiliar device, no MFA or MFA from a new method, follow-on activity | Containment |
| **VPN or travel** | Known egress IP, same registered device, user confirms | Close as benign |

## Containment and response

1. Revoke all sessions and reset the password.
2. Remove MFA methods and inbox rules the user does not recognise.
3. Review what the session accessed. If it reached personal or regulated data, notify the privacy officer.

## Escalation

- **Escalate to:** on-call IR lead
- **Escalate when:** the account is privileged, sensitive data was accessed, or more than one account shows the same pattern

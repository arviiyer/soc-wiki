---
title: Ransomware
type: playbook
tags: [ransomware, incident-response, "mitre:t1486"]
review_interval_days: 365
---
> [!NOTE]
> Sample document shipped with SOC Wiki. It is an outline to adapt, not a finished plan.

## Scope

Any event where files are being encrypted, a ransom note is found, or a known ransomware precursor (loader, mass credential dumping, backup deletion) is confirmed on the network.

## Severity and activation

![How severity is decided](images/severity-flow.svg)

| Severity | Criteria | Who is notified | Response target |
|---|---|---|---|
| **SEV 1** | Critical systems affected, or encryption spreading | Incident commander, CISO, business leadership, privacy officer | Immediately |
| **SEV 2** | Encryption confined to non-critical systems | Incident commander, CISO | 30 minutes |
| **SEV 3** | Precursor activity only, contained to one host | On-call IR lead | 2 hours |

## 1. Detection and analysis

- [ ] Confirm it is real: ransom note, encrypted extensions, or EDR detection
- [ ] Open an incident and assign an incident commander
- [ ] Identify patient zero and how far it has spread
- [ ] Decide whether critical systems or personal data are involved

## 2. Containment

> [!WARNING]
> Check with the business owner before isolating anything that supports critical operations. Teams may need to switch to continuity procedures first.

1. Isolate affected hosts in the EDR. Do not power them off: memory holds evidence and sometimes keys.
2. Disable the accounts the attacker is using.
3. Block command-and-control addresses at the firewall and proxy.
4. Protect the backups: take backup infrastructure off the network if there is any sign it has been reached.

## 3. Eradication

1. Find and remove persistence on every affected host.
2. Reset credentials for every account used on an affected host, including service accounts.
3. Patch the entry point. See [Critical vulnerability response](../vulnerability-management/critical-vulnerability-response.md).

## 4. Recovery

1. Restore from the most recent backup known to be clean, in the order agreed with business leadership.
2. Monitor restored systems closely for reinfection.

## 5. After the incident

- [ ] Timeline written up
- [ ] Lessons-learned review held
- [ ] Privacy officer has decided whether breach notification is required
- [ ] Runbooks and detections updated

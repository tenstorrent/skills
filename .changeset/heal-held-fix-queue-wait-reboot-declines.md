---
"tt-project": patch
---

`tt-project`: a check's self-fix task that dispatch held as a duplicate is cancelled once the check passes again ("healed by itself"), and the hold auto-release lets it go on a check result newer than the hold that still fails (or after an hour with no new result, so a check that stopped running holds nothing). A ready task that another hold keeps (its own lock, say) is no longer booked as waiting on the workers queue. The blocked-time ledger counts overlapping queue-wait episodes of one task once. A reboot wake records the jobs it did not relaunch on the task's result as `reboot.declined_jobs` (`rc`, `why`).

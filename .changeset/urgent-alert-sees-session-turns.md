---
"tt-project": patch
---

Urgent-message alerts: a coordinator-session compaction or cache-refresh turn, which has no run row, now counts as a running coordinator turn, so the alert no longer says no turn is running beside it; each such turn also logs a `coordinator session turn start ... role=coordinator` line.

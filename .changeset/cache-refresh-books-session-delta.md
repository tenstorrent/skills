---
"tt-project": patch
---

Cache refresh: a refresh resumes the coordinator's session, so Claude Code reports the session's running total; the refresh now books only what that total rose by since the replayed wake or the last refresh (never below its own tokens at list price; a report below the last total books as it stands). A one-time model-free repair at daemon start lowers refreshes booked at the whole session total since 2026-11-24 and records that it ran.

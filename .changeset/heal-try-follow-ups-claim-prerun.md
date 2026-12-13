---
"tt-project": patch
---

Heal try: a check changed while its old check ran keeps the new try and the schedule on, and the new check runs next; a hand edit of `schedules.json` and the web app's enable try a new, changed or turned-on heal check like `schedule_set`. Claim checks: a coordinator run's claim probes run before its finish transaction, so they never hold the write lock and are no longer counted "not checked". Root git guard: a `git add` of a notes folder says to give file paths, not that the run would change branches.

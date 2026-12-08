---
"tt-project": patch
---

Urgent check runs no longer wait behind routine waiters in the host's test-slot line (for example another project's run held there by the load guard): for an urgent run the line counts only the waiters it serves first (more urgent, or as urgent and older). Load limits and slot caps are unchanged.

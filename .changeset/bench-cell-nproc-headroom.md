---
"tt-project": patch
---

Bench cells: where no systemd scope can cap a cell's tasks, its `RLIMIT_NPROC` fallback now leaves room for the user's other work on the host to grow while the cell runs (4096 tasks, or the user's live task count if more, within the user's hard limit), so a check suite or device job starting elsewhere no longer makes the cell's own forks fail.

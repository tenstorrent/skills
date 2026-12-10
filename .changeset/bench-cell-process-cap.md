---
"tt-project": patch
---

Bench cells: each cell's agent runs under a process cap, so a fork loop in it stops there: a systemd user scope with `TasksMax` (new setting `bench.cell_tasks_max`, default 512 processes and threads; 0 turns it off), else, where the user's systemd has no `pids` controller, an `RLIMIT_NPROC` limit set that much above the user's live tasks, plus room for the user's other work to grow (4096 tasks, or the live count if more).

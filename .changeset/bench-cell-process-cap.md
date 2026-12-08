---
"tt-project": patch
---

Bench cells: each cell's agent runs under a process cap, so a fork loop in it stops there: a systemd user scope with `TasksMax` (new setting `bench.cell_tasks_max`, default 512 processes and threads; 0 turns it off), else, where the user's systemd has no `pids` controller, an `RLIMIT_NPROC` limit set that much above the user's live tasks. When the cell ends, the runner kills whatever is still in its scope, whatever session it moved to. A cell started from a run under a CPU ceiling keeps that ceiling in its own scope. Where systemd-run fails at run time the cell runs uncapped (said once, as for the CPU ceiling).

---
"tt-project": patch
---

Self-watch now finds and stops the project's own orphaned processes. A process in the project's own service cgroup whose project folder is gone, whose working folder is a deleted test sandbox, or that has no run, task or detach marker, with no live run or the daemon above it, is an orphan: the daemon ends it (TERM, then KILL after 5 s, by process group) at once for a deleted sandbox, or when it forks at `selfwatch.orphan_spawn_s` (default 50/s) for two samples, with one low receipt. A process holding a device, a device broker's client, or outside the cgroup, is only reported. The unattributed-churn status line names the top forking parent and its cgroup. `ttp leftover-procs --orphans [--stop] [--dry-run]` is the supported manual route, so nobody needs a raw kill.

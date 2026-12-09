---
"tt-project": patch
---

Bench cells: a mini-swe-agent command that times out now ends every process it started, not only its process group. The cell's agent becomes a child subreaper and uses a `cellprocs.CellEnvironment` that, on a timeout, kills and reaps all its descendants (found through `/proc/<pid>/task/*/children`), including ones that moved to a new session, so the agent no longer hangs on them. Where systemd-run fails at run time (said once, as for the CPU ceiling), the unscoped cell still gets the same rough `RLIMIT_NPROC` cap, set through `prlimit` as both its soft and hard limit, so the cell's commands cannot raise it; where `prlimit` fails, the cell's stderr says it runs without one.

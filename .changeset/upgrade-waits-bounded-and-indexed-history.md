---
"tt-project": patch
---

Upgrade and daemon tick: `ttp upgrade` flushes each output line, prints what its daemon restart waits on, and stops waiting at its budget, leaving the restart pending for the watchdog (exit 76) instead of running into its caller's timeout. The per-task history lookups behind the coordinator digest (`events` and `runs` by task) now use indexes; on a large project they cost a full table scan each, which made the first tick after a restart last minutes. The first start on an existing database builds the two indexes once, in a few seconds.

---
"tt-project": patch
---

Upgrade and daemon tick: `ttp upgrade` flushes each output line, prints what its daemon restart waits on, and bounds that wait to its caller's limit, so a timeout kill no longer hides where it was. The per-task history lookups behind the coordinator digest (`events` and `runs` by task) now use indexes; on a large project they cost a full table scan each, which made the first tick after a restart last minutes.

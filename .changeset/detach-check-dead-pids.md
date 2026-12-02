---
"tt-project": patch
---

tt-project: `ttp detach --check` and the record sweep read a job as died, not running, when every process of it is dead and only another process's leaked copy of its lock is still held.

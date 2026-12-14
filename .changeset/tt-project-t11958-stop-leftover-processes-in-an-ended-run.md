---
"tt-project": patch
---

`tt-project`:

- leftover-procs --stop: stop the leftovers of any task with no run running, not only an ended one
- leftover-procs --stop: only the request widens to a waiting task; the daemon's own rules keep ended-only
- leftover-procs --stop: a pid the waiting task's hand-off declares in leftover_procs stays
- leftover-procs --stop: a declared pid also stays when it sits in an undeclared leader's group
- leftover-procs --stop: a task that has not ended needs named pids
- ttp detach --stop-pids: an ended run's scope outlives the run, and a task stops its own dead detach job's leftovers
- jobstop: header names the caller's own task

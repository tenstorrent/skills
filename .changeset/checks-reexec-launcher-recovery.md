---
"tt-project": patch
---

`tt-project`:

- checks: a queued detached run re-executes through the runtime launcher and restores its recorded worktree if its old working directory was deleted. A pre-check error after re-execution restarts the checks once in the same process: it first lets go of every lane and host-wide checks slot it holds, then takes them again like a fresh run at its original arrival, so no lock is left held by a descriptor nothing owns. If that restart also fails, exit 75 raises a harness-fault event to the coordinator without waking the task as failed checks; errors from a started check remain ordinary check failures. Parking, yielding or losing its adopted lanes releases its lane and host slot.

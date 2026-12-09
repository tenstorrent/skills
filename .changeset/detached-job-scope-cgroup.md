---
"tt-project": patch
---

A detached job that `ttp detach` puts in a CPU-ceiling scope of its own now has `TTP_CGROUP` naming that scope, as a worker run in its scope already did, so inside the job `ttp detach`, `ttp push --detach` and the checks no longer treat it as sandboxed.

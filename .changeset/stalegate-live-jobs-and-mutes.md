---
"tt-project": patch
---

The stale-gate sweep treats a task whose own detached jobs still run as live, even on a machine whose recent runs failed, so neither the task nor a promise it owns is raised; and a stale_gate event an active `daemon:stale_gate` observation mute matches is counted on that mute and stored muted instead of waking the coordinator.

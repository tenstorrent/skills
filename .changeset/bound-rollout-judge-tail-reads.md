---
"tt-project": patch
---

Run the rollout quality judge's run-file reads on a daemon worker thread and apply its completed verdict on a later loop pass, so restart-time tail reads no longer stall dispatch, events or heartbeat progress.

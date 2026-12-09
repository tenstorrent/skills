---
"tt-project": patch
---

A check run in its own group leaves no process in it when its call returns, on a timeout, a stop and a
normal exit: members that ignore SIGTERM or were left by the leader are ended (SIGTERM, then SIGKILL),
with or without a run token. Test-made checks no longer leave a `pytest` child behind.

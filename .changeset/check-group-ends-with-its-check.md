---
"tt-project": patch
---

A check run in its own group leaves no process in it when its call returns, on a timeout, a stop and a
normal exit: members that ignore SIGTERM or were left by the leader are ended (SIGTERM, then SIGKILL),
with or without a run token. A check of a `ttp checks` run started inside another run's check (a test
worker) carries both runs' tokens, so the outer run ends it even when the inner runner was killed
before its own cleanup.

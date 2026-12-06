---
"tt-project": patch
---

`tt-project`:

- checks: a queued detached run now re-executes through the runtime launcher, so an upgrade's whole-runtime hold protects it from a partially rewritten live tree. A pre-check harness error after the re-exec restarts once in place; an unrecoverable one exits as a harness fault (75), not a failed check.

---
"tt-project": patch
---

`tt-project`:

- checks: a queued detached run now re-executes through the runtime launcher, so an upgrade's whole-runtime hold protects it from a partially rewritten live tree. A failed exec still continues on the old runtime; an unrecoverable pre-check error after a successful re-exec is reported as a harness fault (exit 75), never a failed check.

---
"tt-project": patch
---

A code task that lands its own change with `ttp push` now has the upstream notes its hand-off lists
in `resolves` recorded as fixed in the first version that carries its landed commit, the same way
the push queue records them for a reviewed batch. A landing whose post-landing checks have not run
yet waits for them, and one those checks reverted never records.

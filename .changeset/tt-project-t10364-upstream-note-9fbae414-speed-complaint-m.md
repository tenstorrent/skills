---
"tt-project": patch
---

`tt-project`:

- slowcomplaint: quoted text is no speed complaint; the unreviewed sweep's settle grace for a waiting task counts from its last run's end, not a re-probe's update
- unreviewed sweep: a waiting task's wait on its hand-off also counts from its last run's end, so a failing re-probe never holds its review

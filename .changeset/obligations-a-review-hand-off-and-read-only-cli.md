---
"tt-project": patch
---

A review's hand-off is never checked against the work task's `cells:` line: a task whose work run reported all its cells keeps them on its record and stays unmarked when its inline review hands off, so a receipt naming it is accepted instead of being refused for work already done. `ttp obligation list` and `ttp obligation show <id>` (new) now work inside a run; writes stay refused there.

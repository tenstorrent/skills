---
"tt-project": patch
---

Remote checks now place pytest and general temporary files inside their per-check directory, so exit, signal and orphan cleanup remove that temporary tree with the rest of the check.

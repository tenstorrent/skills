---
"tt-project": patch
---

`tt-project`:

- spill health retry helper is named probe_due and its backoff has no exponent cap
- spill health stale-result helper name is unique
- restore unrelated probe_due names touched by the rename

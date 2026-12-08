---
"tt-project": patch
---

Hand-off checks: the `defined:`, literals and callers checks' git reads wait at most the hand-off check's time left, not a minute each, and start none past it; a `defined:` or literals read cut short sends nothing back. A `callers:` key now counts wherever it sits in the hand-off, and an empty list under a self-check label counts as missing. The self-check label parsing and the `callers:` names are read in one place.

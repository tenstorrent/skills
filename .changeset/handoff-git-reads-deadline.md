---
"tt-project": patch
---

Hand-off checks: the `defined:`, literals and callers checks' git reads wait at most the hand-off check's time left, not a minute each, and start none past it; a literals read cut short sends nothing back. The self-check label parsing and the `callers:` names are read in one place.

---
"tt-project": patch
---

Remove four false positives: read-only shell loops no longer prompt for a change rationale; a run's
recorded output folders count as its own in the side-effect scan and no-effects claim; quoted owner
words cannot make a scoped exception look general; and a retired-rule echo needs four plain prose
words, a distinctive name or a `ttp` command instead of matching a common short phrase.

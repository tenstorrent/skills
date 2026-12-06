---
"tt-project": patch
---

Waiting tasks skip repeated model turns when their probe or planned check has the same answer the last run already waited on. `ttp stats --wakes` reports same-answer skips, and `ttp waste` counts planned checks that only handed their wait back.

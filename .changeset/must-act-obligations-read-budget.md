---
"tt-project": patch
---

A slow obligations database read no longer holds the coordinator tick: the unowned-order scan uses a private read-only connection with a 15-second budget and reports that open orders were not read instead of giving a false all-clear. Regression coverage also checks that compaction wakes apply their digest actions beside the session note.

---
"tt-project": patch
---

Code hand-offs meet the model-free slop scan of the run's diff: a first hand-off whose diff adds
what the scan counts (duplicates, globals, magic numbers, incident-style comments) is sent back with
the findings listed, and the next one goes through with them noted for the reviewer, so the gate
never loops. A scan that cannot run or finish in its time box never holds a hand-off, and
`worker.handoff_slop_check` set to false turns the gate off.

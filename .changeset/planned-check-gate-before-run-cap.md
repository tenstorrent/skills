---
"tt-project": patch
---

Wake gate: a due planned check at its run cap is put to sleep by the wake gate before the cap is checked, so it no longer blocks, costs a coordinator turn to requeue and then wakes with no gate decision; a real wake still meets the cap. Wake stats count a `waiting` hand-off that asked for a higher tier and was escalated as work found, not as a wait handed back.

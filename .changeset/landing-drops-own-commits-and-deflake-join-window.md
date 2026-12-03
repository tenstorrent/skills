---
"tt-project": patch
---

Landing drops: a revert counts against a task only when it took out that task's own commits after its landing, so the other tasks of the same review are no longer blamed; a later re-land clears it. The daemon's sweep judges for one short time slice a tick (`landed.drops_slice_s`) and carries on next tick, so it never holds the loop. Deflake tasks wait a short join window (`gates.deflake_join_min`, default 60 minutes, 0 = start at once) instead of the next day, a later flake joins the queued one, and a sweep over a task held only by that window skips model-free.

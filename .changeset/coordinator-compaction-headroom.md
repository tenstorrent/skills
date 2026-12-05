---
"tt-project": patch
---

A coordinator session now compacts only once the size a compaction leaves is at most
`coordinator.session.compact_target_frac` (0.5) of the trigger, so the next several wakes do not
compact again; before, the trigger sat about 100k tokens over a floor that fixed overhead made large,
and every wake compacted (6 to 11 minutes and about $2 each). The restore block after a compaction
shrinks its chat tail and older wakes to a tenth of that target (memory, order ledger and note are
kept), and a compaction that grows the session or leaves more than the target is logged as a fault.

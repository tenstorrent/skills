---
"tt-project": patch
---

Stalled-tick alerts name frames in the runtime's subpackages too, and an urgent message's running step is cut before its ack is posted, so a busy urgent lock no longer delays the cut. The frame namer and the urgent ack each have one shared helper, and the stall record is read in one place.

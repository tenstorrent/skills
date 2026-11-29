---
"tt-project": patch
---

`ttp push` (and `--detach`) waits up to 30 s for a busy check scratch, then exits 75 with one plain line naming its holder instead of a traceback; the push queue leaves such a batch's rows approved for the next tick; recovery no longer probes the lock of a scratch its live owner still reserves.

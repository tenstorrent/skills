---
"tt-project": patch
---

Tests only: a chat listener that re-executes on a runtime update prints each message posted before, during and after the exec exactly once, with and without `--ack`. The detached-job lost-marker test no longer depends on where its temp dir lives (a run folder's temp dir counts as inside the run folder).

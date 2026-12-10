---
"tt-project": patch
---

`tt-project`: a post-landing check that holds a local checks slot under host load now gives it up as soon as any other check waits for a host-wide checks slot (queued, or parked behind the load guard), instead of only when its local slot budget ends (where spill hosts are set and the check can spill); the run is re-queued to spill, so task checks and landings are not held behind asynchronous post-landing runs.

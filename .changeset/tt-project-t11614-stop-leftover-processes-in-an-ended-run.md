---
"tt-project": patch
---

`tt-project`:

- runner stops what an ended run left in its own ttp-worker scope; `ttp detach --stop-pids` takes pids left in an ended run's scope of any task
- a detached push and what it starts carry the outlives-run marker, so a run's end never stops them
- the cell NPROC fallback test asserts the cap _nproc_cap sets, not a loose bound
- run-end scope stop spares shared ssh connection masters; a run that lost its supervisor has its worker scope stopped too

---
"tt-project": patch
---

The blocked-time ledger classes a queue-wait episode by the wait the task had: an episode stored without its probe (every one kept before probes were stored) reads the `start_when` the task passed or its waiting hand-off, so a planned time-probe wait, a landing wait and a task's own polling of its jobs stop counting as `queue:own`; an urgent episode wholly inside the task's own blocked row is counted once.

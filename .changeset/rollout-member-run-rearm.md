---
"tt-project": patch
---

A run's `ttp rollout arm FLAG PROJECT:MODEL --fix TASK --replay RUN` now re-arms one rolled-back alternate model, as `ttp rollout status` suggests: PROJECT must be registered, the member key itself must be rolled back, and for a flag that routes work to a model the replay must have used MODEL. Every other re-arm check is unchanged.

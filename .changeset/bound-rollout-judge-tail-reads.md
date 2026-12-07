---
"tt-project": patch
---

Bound the rollout judge's uncached run-tail reads per pass. Incomplete passes keep their cache and wait instead of acting on partial evidence, so daemon restarts no longer stall the main loop reading every judged run.

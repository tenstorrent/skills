---
"tt-project": patch
---

The wait-wake gate skips a probe pass with the answer the last turn already saw only once in a row; the next pass of it wakes a real turn instead of sleeping until the skip cap. Every recorded skip of that kind had ended in a cap wake that found work. The daily wake-gate line now splits skip misses by decider (rules, the watcher, Jev).

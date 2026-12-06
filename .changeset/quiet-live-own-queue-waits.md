---
"tt-project": patch
---

Queue waits: an urgent task waiting only on its own live detached job no longer raises repeated queue-wait alerts. A dead job, failed step or deadline still alerts; urgent own waits use the configured escalation mark, and a healthy interval keeps the existing episode and doubling schedule.

---
"tt-project": patch
---

Queue waits: an urgent task waiting only on its own live detached job no longer raises repeated queue-wait alerts. A dead job, failed step or deadline still alerts. Urgent own waits now raise at the project's queue_wait_escalate_min (default 30 minutes), and a healthy interval keeps the existing episode and doubling schedule even when its probe is reworded.

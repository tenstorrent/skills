---
"tt-project": patch
---

Run cap: filed evidence text no longer restarts a task's run count; only a receipt (the obligation's, a milestone's or its own part) or a delivery does, so a task that rewords its filed progress every run still reaches `chains.max_task_runs`. A task's part receipt on a shared obligation is kept as first filed, so filing it again is no new step.

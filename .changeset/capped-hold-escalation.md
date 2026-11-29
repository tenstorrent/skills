---
"tt-project": patch
---

A task at its hard run cap (`chains.max_task_runs` and the other per-task run caps) is no longer escalated or auto-proceeded by hold escalation, so it cannot loop between a proceed and the cap's refusal; its run-cap event stays the one signal. Hold escalation counts a blocked or waiting hold's age from the task's last run, not from its first wait. A capped waiting task whose retry_when probe passes raises one event to its coordinator naming the probe and its exit, and still starts no run. A GLM wait on endpoint pacing ends no earlier than the quota reset the quota reports, within the per-task wait bound.

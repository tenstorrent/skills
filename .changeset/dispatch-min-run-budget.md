---
"tt-project": patch
---

Dispatch no longer starts a run for a task that has already spent budget and has less than `budget.min_run_usd` left (default $3, at most half the task's budget, 0 turns it off): the task is held with one `task_budget_exhausted` event telling the coordinator to raise its budget within the caps, split it, or close it. Urgent and user-ordered tasks keep their existing top-up rules.

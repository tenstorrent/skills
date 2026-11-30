---
"tt-project": patch
---

glmwait: `providers.chat.glm_wait_max_min` (default 30) is a hard per-task total of all a task's GLM window waits, checked at every start-loop pass, so a task whose waits reach the bound falls back at once even while it is undispatched. A wait whose task is held by another gate, is not re-tried, or outlives the bound ends at the next pass. A wait counts only up to its window, in its record and in the task's wait total, also when a full slot, a busy resource or the budget kept its task past the window before it started or waited again, so time under another gate is never GLM wait. The wait record (state/glmwait.jsonl) gains the end reasons `other hold` and the outcome `held` for a wait another gate ended.

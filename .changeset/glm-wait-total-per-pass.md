---
"tt-project": patch
---

glmwait: `providers.chat.glm_wait_max_min` (default 30) is a hard per-task total of all a task's GLM window waits, checked at every start-loop pass, so a task whose waits reach the bound falls back at once even while it is undispatched. A wait whose task is held by another gate, is not re-tried, or outlives the bound ends at the next pass; its record and the task's wait total count only the wait's own minutes, never time under the other gate. The wait record (state/glmwait.jsonl) gains the end reasons `other hold` and the outcome `held` for a wait another gate ended.

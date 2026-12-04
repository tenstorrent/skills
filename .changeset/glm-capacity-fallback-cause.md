---
"tt-project": patch
---

`ttp stats --glm-share` splits the "GLM capacity fallback" hours by the cause that sent each run off GLM: the wait skipped for urgent or user-ordered work, another exempt start, the wait switched off, the window opening beyond the wait bound, the wait expiring, a run that started on GLM and was refused mid-run, or other. A start that does not wait, and a run refused mid-run, now record their cause in the route; older runs are read back from their records, and each line says how many were recorded and how many read back.

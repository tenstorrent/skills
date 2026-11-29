---
"tt-project": patch
---

glmshare: a Claude run of a task picked for GLM (code arm `glm`, or the glm_work arm) that fell back because GLM had no room (route fallback `quota`, `paced` or `busy_wait_expired`) is held as "GLM capacity fallback", not "holdout": the code arm's reason "coin at holdout 0.1" names the coin, not the holdout arm. It is not the user's rule. route.py notes that a flash model reachable only through a tier never gets refusals counted, so it stays on the core provider until it is benched.

---
"tt-project": patch
---

glmshare: a Claude run of a task picked for GLM (code arm `glm`, or the glm_work arm) that fell back because GLM had no room (route fallback `quota`, `paced` or `busy_wait_expired`) is held as "GLM capacity fallback", not "holdout"; it is not the user's rule. A glm arm's reason "coin at holdout 0.1" names the coin, not the holdout arm, so its other fallbacks (a rerun, an escalation) are no longer read as holdout either. route.py notes that a flash model reachable only through a tier never gets refusals counted, so it stays on the core provider until it is benched.

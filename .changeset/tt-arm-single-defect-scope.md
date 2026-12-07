---
"tt-project": patch
---

A project can narrow its GLM work arm with `ttp rollout arm glm_work <project> --scope single_defect`: only single-defect code repairs (restore, deflake, nit fix; no test deletion, new rule or verdict logic, or outside-repo input) go to the TT arm, other code tasks stay on Claude, and non-code work is unchanged. The scope is recorded in the rollout ledger, a re-arm with it starts a new judged window, and the judge compares the arm with the Claude tasks of the same scope. The default `all` is unchanged.

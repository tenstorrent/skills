---
"tt-project": patch
---

`ttp task superseded` on a branch that landed as rebased still refuses a commit that changes none of the files the handed-off head changed, so another change that landed in between is not recorded as the task's work.

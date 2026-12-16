---
"tt-project": patch
---

The code-task prompt now tells a code task to run its suites through the pooled `ttp checks`, not its own detached pytest run. The daemon raises one model-free must-act item (`own_suite_long`) when a code task's own detached pytest job has run 30 min, asking the coordinator to steer the task to `ttp checks`; bench, device and profiling jobs and tasks of other kinds are left alone.

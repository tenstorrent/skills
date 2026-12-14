---
"tt-project": patch
---

`tt-project`:

- ttp detach --list/--stop: a job a coordinator run launched for a task is listed under it and stopped by its bare name by that task's runs
- ttp detach --task: refuse --remote; _own_stop reuses caller_task; task_jobs reads ancestors once
- killguard: a job a coordinator run launched for a task is not that task's own job group

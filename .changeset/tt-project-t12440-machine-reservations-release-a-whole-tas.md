---
"tt-project": patch
---

`tt-project`:

- taskreap: release a reservation its open task no longer needs at the next sweep
- taskreap: a task out of the queue keeps its reservation while a detached job of it runs
- taskreap: count a task's remote detached jobs too (jobstop.task_job_count)

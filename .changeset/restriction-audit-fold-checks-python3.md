---
"tt-project": patch
---

Restriction tool audit folds new hits into the open task of its family instead of queuing another; a task's checks, a push batch's checks and `ttp checks` put the pinned env's bin before the project venv's, so all three resolve the same python3 and a task's pass carries into the batch

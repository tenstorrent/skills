---
"tt-project": patch
---

A wake's workspace set-up no longer moves, resets or removes a task's worktree while a detached `ttp push` of that task is still checking it: the task's start waits for the push (no failed try counted) and goes on once it ends.

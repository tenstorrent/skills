---
"tt-project": patch
---

A TT-model run on a code task is told to work and commit only in the worktree it was given, never to make one with `git worktree add` or work in a copy under `/tmp`, even when the task text says to work in its own worktree. Runs that made their own worktree ended on the guard against writes outside it and lost their work.

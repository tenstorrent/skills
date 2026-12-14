---
"tt-project": patch
---

`tt-project`:

- glm judge: a refusal of a write in the task's own worktree of another repo counts against no arm; the guard allows that registered, task-named worktree; a spec that writes a live copy stays on core
- glm guard: a run may make, commit in and remove its own task-named worktree of another repo with git; the judge forgives a removed one only from a scratch folder; branch names take a prefix

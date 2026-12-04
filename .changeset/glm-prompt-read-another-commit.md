---
"tt-project": patch
---

GLM code runs are told how to read or run another commit's files (`git show <rev>:<path>` or `git archive <rev>` into their scratch folder) and not to use `git worktree`, `git checkout`, `git commit` or `git stash` outside their own worktree, so a compare-with-base step no longer trips the guard. A replay test shows the guard allows those commands and refuses the forms they replace.

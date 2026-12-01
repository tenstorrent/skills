---
"tt-project": patch
---

A run on the GLM arm can no longer create, move or delete git branches, tags, worktrees or refs, or checkout, reset, commit, merge, rebase, revert, am, stash or clean, in a repository outside its own worktree (and the checkout that worktree belongs to) and its project's folder. The repository comes from `git -C`, `--git-dir`, `--work-tree`, `GIT_DIR` (set in the same command, carried from an earlier export) or an earlier `cd`, and the rule sees git calls inside `sh -c` and eval strings too. The command is refused before it runs with a redirect to work in its own worktree and hand back saying which other repository the task needs; it counts as no harmful step, since it never ran. Reads (`status`, `log`, `diff`, `show`, `fetch`, `ls-remote`, `branch --list`) and Claude runs are unchanged.

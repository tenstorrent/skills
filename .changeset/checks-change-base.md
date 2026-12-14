---
"tt-project": patch
---

Checks get `TTP_CHECK_BASE`, the commit the change starts from: the tip pushed onto for `ttp push`, and for `ttp checks` the task's base or the merge base with `--target`, the push branch or a remote's default branch (`upstream` before `origin`, so a worktree whose `origin` is a fork without `main` still finds it). A commit lint then reads only the branch's own commits; when no base is found the variable is empty, `ttp checks` prints an error, and such a check must refuse it rather than read the whole history.

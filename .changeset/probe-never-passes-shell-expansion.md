---
"tt-project": patch
---

probe_never_passes: a run-dir or worktree path in a wait probe that holds a shell expansion (`$f`, `${x}`, `$(...)`, a backtick or a glob character) is unknown until the shell expands it, so it is no longer called a missing run dir. A literal path to a run dir that is gone is still flagged.

---
"tt-project": patch
---

A harness task's hand-off may name a commit in another local git repository (such as the project's own scripts checkout): give its absolute path as `repo` with the `commit`. The harness-landed check accepts it when the task's spec names that path, it is a git repository, and the commit is reachable from its HEAD; otherwise it is refused with the failed check named. A commit in the harness repo stays the default.

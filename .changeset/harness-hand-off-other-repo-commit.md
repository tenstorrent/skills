---
"tt-project": patch
---

A harness task's hand-off may name a commit in another local git repository (such as the project's own scripts checkout): give its absolute path as `repo` with the `commit`. The harness-landed check accepts it when the task's spec names that path, it is a git repository, and the commit is reachable from its HEAD; otherwise it is refused with the failed check named. A commit in the harness repo stays the default.

A user-marker path in a wait's probe that cannot be resolved (a variable left unexpanded, or a relative path with no project root) now keeps the wait gated instead of reading as not gated, so a user's hold stays in the needs-you line.

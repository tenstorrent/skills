---
"tt-project": patch
---

`ttp note --to` and `--reply`: a landed claim that names no commit is judged by the task's own successful pushes first, so a note sent from a notes-only worktree after a push from another worktree goes as written. A note to another project is never rewritten: one whose landed claim does not check out is refused (exit 2) with the reason and the commit checked, and nothing is filed. Local progress notes keep the old marking.

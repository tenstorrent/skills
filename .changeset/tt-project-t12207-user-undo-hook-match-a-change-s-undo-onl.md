---
"tt-project": patch
---

`tt-project`:

- user_undo: match a change only where its undo steps run and never through a path behind an expansion
- user_undo: take where an undo runs only from the commands that run each of its steps, on one machine for all
- user_undo: an undo whose steps run on different machines is guarded on each of them

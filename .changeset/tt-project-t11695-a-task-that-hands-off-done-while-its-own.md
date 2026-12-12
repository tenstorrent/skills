---
"tt-project": patch
---

`tt-project`:

- jobstop: a done hand-off with unnamed live detached jobs is held waiting on them, never stopped silently
- jobstop: a done hand-off held for its jobs is held again on the next done; docs and wording
- daemon: a done hand-off held for its jobs drops the other wait and on_pass keys

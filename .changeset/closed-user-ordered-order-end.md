---
"tt-project": patch
---

A closed machine change recorded with `--user-msg` can now still take its order end: `ttp machines change edit
<id> --order-ends "<the user's words>"` with `--order-end-at` or `--order-end-probe` works on a closed entry
(any other edit of a closed entry is still refused), and the daemon stamps closed entries' order ends too.
Before, closing such an entry left its undo refused for as long as the entry was kept.

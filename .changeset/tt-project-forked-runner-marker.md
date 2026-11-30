---
"tt-project": patch
---

`tt-project`: tests that need the forked runner's per-test temp home carry the `needs_forked_runner` marker, so the post-landing suite selects them with `-m` (under xdist `-m "not needs_forked_runner"`, then `-m needs_forked_runner` without it) instead of a 56-id deselect list; a marked test that reaches an xdist worker is skipped with its reason.

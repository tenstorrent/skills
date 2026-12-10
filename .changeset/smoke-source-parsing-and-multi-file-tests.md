---
"tt-project": patch
---

Landing smoke: a test that parses a changed module's source and quotes its name now ranks nearest, and a test naming several changed files outranks one naming a single file; plugin manifests and the shared template names no longer count as a named file. The cap stays 150 tests, so smoke time is unchanged (about 102 s against 120 s on this host under load).

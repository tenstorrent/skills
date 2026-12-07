---
"tt-project": patch
---

`tt-project`: the orphan scan reads a process's argv through jobstop's one reader instead of its own copy, and a test pins the test-session folder prefix to the one the scan looks for.

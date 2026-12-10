---
"tt-project": patch
---

The landing smoke's added tests are ranked by how near they are to the change (a test naming a changed function, its callers up to two hops out, a changed file's name or a scan of the changed folder) and fill the cap nearest first; an unchanged test of a changed test file stays in when it names a changed function, and a case file expands to its nearest tests instead of overrunning the cap. The test-name index is built once per run, which cuts the selection time.

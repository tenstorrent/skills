---
"tt-project": patch
---

`ttp push --result` given a relative marker path (run in the markers' folder) reads the push's own run lock again. It used to look for the lock under the current folder, read the missing file as free and mark a live push failed, which woke its task for nothing.

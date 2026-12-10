---
"tt-project": patch
---

`ttp push --result` given a relative marker path (run in the markers' folder) reads the push's own run lock. It used to look for the lock under the current folder, read the missing file as free and mark a live push failed, which woke its task for nothing. A detached push that finished without pushing (failed, cancelled or died) now exits 3 with or without `--pushed`, after printing its failure and reason; the daemon already wakes a task waiting on it with that reason, and a `when:` hold or a `start_when` on it now ends, as before, instead of being reported as a broken probe.

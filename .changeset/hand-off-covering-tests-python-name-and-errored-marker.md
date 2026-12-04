---
"tt-project": patch
---

The hand-off covering-tests gate now looks up a bare `worker.handoff_python` name such as `python3` on PATH, and a
setting that names no executable is ignored with a line in the covering-tests note saying why, instead of silently
falling back. A head where every covering test errored (or none passed) no longer writes the pass marker, so a fix
at the same head runs the tests again; a head where at least one covering test passed is marked as before.

---
"tt-project": patch
---

GLM records guard: inline python in a command (`python3 -c`, a `python3 -` heredoc) that names a records file now runs when the run-time judge (pyaudit) watches that python, since the judge refuses its writes to records and outside the run as they happen; read-only inline code no longer gets refused for a `.replace(` or an `open(`. With no judge, such inline code stays refused as before. The static write reading is unchanged.

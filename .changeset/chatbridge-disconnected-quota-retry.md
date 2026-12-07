---
"tt-project": patch
---

A minute-quota retry now stops when its client disconnects during the wait, avoiding another upstream request for an answer nobody can read. Minute windows still do not stop a connected run.

---
"tt-project": patch
---

checks: a spill host whose ssh route is down (its latest shared health check failed on ssh within the last few minutes) counts as out of reach before its lock is looked at, so a held lock on a host nobody can reach no longer makes it "busy" and keeps the checks waiting. When every spill host is out of reach the existing fallback runs the checks here; a reachable but busy host still waits under the load gate.

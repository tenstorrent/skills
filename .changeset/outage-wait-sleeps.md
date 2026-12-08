---
"tt-project": patch
---

A waiting task whose wait sits on a machine with a known outage (its probe's ssh host or lock resource, or a resource of the task on that machine; any project's record counts) no longer gets planned-check or timer model wakes: the wake gate skips them with no run and counts them in its daily line, and the outage's end (cleared or expired) wakes the task once. wake_now, an `urgent:` line, a user order and real events still wake it.

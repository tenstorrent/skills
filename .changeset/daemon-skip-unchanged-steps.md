---
"tt-project": patch
---

The daemon's dispatch, push tending, task reconciling and lock reaping steps now skip a tick when the
state they are keyed on has not changed since their last whole pass: the write counts of the tasks, runs
and push-queue tables (from any process), what the gates let start, and for push tending the folders it
reads (queued pushes, detached jobs, host-run and job-stop requests). A pass cut short at its time budget
is not whole, so the next tick goes on. Each step still runs at least every 15 s, so timers, `start_after`,
lock release and expiry, config changes and a new push-branch tip are seen within that. Direct calls of
these steps are never skipped.

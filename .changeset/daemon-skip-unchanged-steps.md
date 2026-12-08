---
"tt-project": patch
---

The daemon's dispatch, push tending, task reconciling and lock reaping steps now skip a tick when nothing
they read has changed since their last full pass. What they read is the write counts of the tasks, runs and
push-queue tables (from any process), the gates' say on new work, and the folders they read (lock slots,
queued pushes, detached jobs, host-run and job-stop requests). Each step still runs at least every 15 s, so
timers, `start_after` and lock expiry are seen within that. Direct calls of these steps are never skipped.
This cuts the idle daemon's CPU.

---
"tt-project": patch
---

`tt-project`:

- a command schedule whose ssh route (an access bridge or tunnel) is down reads route down, not could not run, and queues no fix task
- route-down comments reworded
- a route-down run needs the line on every could-not-run line, reads merged stdout, reports under the schedule's own source and restarts the could-not-run grace clock

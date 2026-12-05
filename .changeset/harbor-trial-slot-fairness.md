---
"tt-project": patch
---

Terminal-Bench trial slots now use a FIFO ticket queue, so an existing waiter gets a released slot before the previous holder can re-take it. Stale tickets from dead processes are discarded.

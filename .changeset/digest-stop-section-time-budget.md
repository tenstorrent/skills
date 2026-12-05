---
"tt-project": patch
---

The coordinator digest's "stops not yet confirmed" section reads run folders for at most 10 seconds. On a loaded disk it used to list every run folder of up to 200 stopped tasks and could hold the daemon's tick for minutes; now it stops, says how many tasks it did not read, and counts their jobs as not known to have stopped.

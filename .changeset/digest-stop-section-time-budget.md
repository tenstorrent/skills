---
"tt-project": patch
---

Building the coordinator digest reads task run folders for at most 15 seconds, checked per run folder (the "stops not yet confirmed" section for at most 10). On a loaded disk it used to list every run folder of up to 200 stopped tasks and could hold the daemon's tick for minutes; now it stops, says how many stopped tasks it did not read (their jobs count as not known to have stopped) and leaves an open task's host note out.

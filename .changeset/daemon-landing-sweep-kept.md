---
"tt-project": patch
---

The daemon keeps the landing sweep's answers across restarts (for `landed.drops_recheck_h`, 6 h by default), so a restart no longer re-reads git for every recent done code task in `reconcile_tasks`; a sweep a tick budget stopped goes on with the tasks it did not reach. A new `spawn_rate` event (`spawnwatch.per_min`, `spawnwatch.sustain_min`) is raised when the daemon's own process starts stay above the limit for 20 minutes.

---
"tt-project": patch
---

De-slop scans at a run's end: the hand-off gate and the review's block share one delta per finish, the block is bounded by a share of the step's time left, a lean re-reap runs no scan, the scan cache evicts its oldest entries instead of clearing and its file is rewritten only when it changed.

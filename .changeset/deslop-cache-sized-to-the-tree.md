---
"tt-project": patch
---

De-slop scans: the scan cache grows to hold the trees it reads, so a repository with more scanned files than the cache floor rescans from the cache; the daemon forgets a task's warm-scan record when its run ends; a `deslop.budget_s` of 0 or less means the default in the review block.

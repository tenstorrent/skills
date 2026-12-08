---
"tt-project": patch
---

A check run that the load guard would hold for its full test-worker count now starts at once with the workers that fit under the host's cores, and its grant line names the count. The guard still holds while even the fewest workers (`checks.load_guard_min_workers`, default 2) do not fit.

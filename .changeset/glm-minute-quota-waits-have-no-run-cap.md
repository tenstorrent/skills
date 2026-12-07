---
"tt-project": patch
---

`tt-project`: minute-window quota 429s no longer stop a GLM worker run or bench cell after 300 seconds of accumulated waits. The bridge keeps waiting for each reset and resending the same call; these waits count as server wait rather than agent silence for workers as well as bench cells, while the run's own wall-clock limit still applies. Hourly or longer token-quota windows still stop for fallback.

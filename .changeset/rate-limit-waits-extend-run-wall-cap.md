---
"tt-project": patch
---

Chat-provider runs: time the bridge spent waiting out the endpoint's rate limit (quota or 429 waits) now extends the run's wall-clock limit, as `ttp lock` waits do, together by at most one limit. The extension shows in the run log and in exit.json (`wall_extended_s`).

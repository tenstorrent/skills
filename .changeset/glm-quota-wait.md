---
"tt-project": patch
---

glmwait: behind the new release flag `glm_quota_wait` (key `route.glm_work.quota_wait`, off by default), a non-urgent run picked for GLM that would fall back to Sonnet because GLM had no room (route fallback `quota`, `paced` or `busy_wait_expired`) waits model-free for GLM's next window instead, but only when that window opens within `providers.chat.glm_wait_max_min` (default 30) and never longer than that in all. The quota alternate still comes first; urgent and user-ordered work never waits; no in-flight cap changes. `ttp status` shows each wait ("queued, waiting for GLM's window at <time> (at most N min), then Sonnet"), and each ended wait adds one line to `state/glmwait.jsonl` (task, tier, waited seconds, reason, outcome glm/alternate/sonnet) and its seconds to the block ledger (rule `glm_wait`).

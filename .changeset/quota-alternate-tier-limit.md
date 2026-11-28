---
"tt-project": patch
---

Quota alternates (glm_quota_alt): an entry of `providers.chat.quota_alternates` may be `{"model": "<id>", "tiers": ["light"]}` besides a plain model id, so a model that passes only the light bar serves light runs only. A run of another tier, and a watcher call, skip it; a malformed entry is ignored.

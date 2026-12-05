---
"tt-project": patch
---

Chat in-flight backoff is per model: refusals halve only the refusing model's level, while global slot leases keep total calls at the user's cap. Priority classes and call counts are also tracked per model.

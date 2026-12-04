---
"tt-project": patch
---

Wake gate: a waiting task whose probe still says not yet is no longer woken by the plain fallback when no rule or Jev verdict decides; it sleeps with the usual backoff, and the skip cap and hard ceiling still wake it in the end.

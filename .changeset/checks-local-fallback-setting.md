---
"tt-project": patch
---

checks: `delivery.checks_local_fallback` (default true). Set to false, a check that can spill never runs on this host once no spill host can take it: post-landing, push, landing and `ttp checks` runs re-queue as busy and wait, telling each spill host and why it is unusable.

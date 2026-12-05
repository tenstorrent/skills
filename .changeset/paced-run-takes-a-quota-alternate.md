---
"tt-project": patch
---

GLM quota alternates: a run the host's per-minute pace sheds from GLM (route fallback `paced`) now starts on a listed quota alternate with room before it falls back to the core provider, under the same eligibility as an empty bucket (`glm_quota_alt` on, class, tiers, served, rollback, fit). The route entry keeps `paced` as the cause (`quota_alt.cause`), with `to` the alternate.

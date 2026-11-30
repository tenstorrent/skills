---
"tt-project": patch
---

GLM pacing adapts to minute-cap 429s: a minute 429 lowers this host's calls a minute to the count it had sent in that minute, and the pace climbs back one call a minute; `providers.chat.quota.pace_adaptive: false` keeps the fixed `pace_per_minute`.

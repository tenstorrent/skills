---
"tt-project": patch
---

Code routing: a code run the GLM work route could not start on the endpoint (quota, down, busy and the other fallback causes) and that falls back to core now keeps the Sonnet code route's decision in its note instead of recording `unknown`, so `ttp stats --code-routes` and the share alarm count it as taken. For those runs the code route's Sonnet wins over a configured fallback model.

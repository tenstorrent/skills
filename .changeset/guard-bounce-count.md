---
"tt-project": patch
---

The daily review now counts guard bounces for every project on the host: runs on a TT model (GLM or an alternate) that a guard refusal sent back to Opus. It shows one line per day for the last 7 days, with per-project counts and the model-hours Claude then ran, and then the guard rules worst first. Each project is read only, from its own run records. `ttp stats <project> --guard-bounces` prints the same lines.

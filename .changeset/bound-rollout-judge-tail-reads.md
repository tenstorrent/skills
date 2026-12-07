---
"tt-project": patch
---

Keep rollout judging from stalling the daemon loop: bound cold run-tail reads per wave pass, resume from cached tails on later passes, apply GLM work verdicts after equivalent config reloads, and keep the last verdict when a judge fails.

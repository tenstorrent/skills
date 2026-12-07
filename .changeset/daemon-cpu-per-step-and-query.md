---
"tt-project": patch
---

The daemon's periodic `spawns:` log line now also names the 5 loop steps that used the most CPU and the 5 database statements that took the most time, each with its calls and rows (literals cut out, so one statement with different values counts once). A `tick_step_slow` event now says how much CPU the slow step used.

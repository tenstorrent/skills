---
"tt-project": patch
---

An Opus advisor call (`ttp advise`) now stops at 10 minutes, under a run's 15-minute shell limit, and still logs its row when a `timeout` or the shell limit ends it. The judge also reads a cut-off advisor shell call from the run's trajectory, so a bounce after it stays neutral.

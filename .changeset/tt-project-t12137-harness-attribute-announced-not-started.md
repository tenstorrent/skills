---
"tt-project": patch
---

`tt-project`:

- self-change metrics: count announced-not-started work apart from claims that did not hold
- claim check: say when no fetch ran, keep claim probes running when the commit scan fails
- slurm guard: fail closed on stdin-driven scontrol, read shortened scontrol actions as every action they may be
- slurm guard: count a stdin scontrol as a lookup only behind command's own -v or -V

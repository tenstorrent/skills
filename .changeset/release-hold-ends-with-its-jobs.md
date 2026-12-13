---
"tt-project": patch
---

A release hold (`ttp upgrade <name> --hold`) can now name the jobs it covers with `--until-job task:<id>`, `detach:<job path>` or `slurm:<job id>` (repeatable; `--expires` is an alias of `--until`). It ends by itself, model-free, as soon as none of them is live, within its 7-day hard end; a job that cannot be read counts as live. The daemon looks again every few minutes for a hold with a probe or jobs instead of waiting for its time, so its automatic upgrade resumes soon after the jobs end.

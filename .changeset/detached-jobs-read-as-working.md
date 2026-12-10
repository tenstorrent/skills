---
"tt-project": patch
---

A task handed off blocked, queued or waiting while its own `ttp detach` jobs still run now reads as working: the claim check accepts "task #N is running" (and judges "stopped" false) while those jobs hold their locks, the coordinator digest's task row, `ttp status` and the web app's task rows say `working: N detached job(s) running`, and the self-watch's detached-job count includes them. Its hold is not escalated as a convenience hold and raises no urgent queue-wait or start-gate wait while those jobs run. `ttp detach --remote` jobs whose host still answers count too, and the ETA reader counts a job as open only while its driver lives.

---
"tt-project": patch
---

A task handed off blocked, queued or waiting while its own `ttp detach` jobs still run now reads as working: the claim check accepts "task #N is running" (and judges "stopped" false) while those jobs hold their locks, the coordinator digest's task row says `working: N detached job(s) running`, and the self-watch's detached-job count includes them.

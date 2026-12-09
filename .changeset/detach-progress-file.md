---
"tt-project": patch
---

`ttp detach --progress-file <path>`: a job that writes its own log or heartbeat instead of stdout declares it, and recent writes to it count as progress for stale_gate and waits, so a healthy job with an empty stdout log no longer raises a stale alert.

---
"tt-project": patch
---

ssh wrapper: the slow-connection check runs its test session in a session of its own, so a stop sent to the caller (a timeout, a run stop) no longer makes it close a healthy shared connection, and each of its connection checks also ends at `ssh.slow_mux_s`, so a hung one cannot block later checks for that host

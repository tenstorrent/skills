---
"tt-project": patch
---

ssh wrapper: a shared connection that still answers but takes `ssh.slow_mux_s` seconds (default 20, 0 = off) or longer to start a session is stopped gracefully, so the next ssh opens a fresh one; a background `true` through it times this at most once a minute per host, and each stop is logged to `~/.tt-project/ssh-mux-stops.log`

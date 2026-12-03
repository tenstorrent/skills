---
"tt-project": patch
---

`tt-project`:

- Self-watch: probe the daemon's own host here, never over ssh to its own alias
- Self-watch own-host probe: use netwait.own so a failed lookup falls back to ssh; docs say the own host is probed here

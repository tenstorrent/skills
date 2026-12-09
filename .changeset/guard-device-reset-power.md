---
"tt-project": patch
---

Runs cannot reset or power a machine without a ledger allow: `ttp machines change add <alias> ... --allows reset|power` stores a structured field. PATH wrappers for tt-smi, ipmitool, tt-device-mcp and sudo, an always-on Python audit hook (subprocess, exec and spawn events, any path) and the shell hook (also behind sudo, `sh -c` and `ssh <alias>`) refuse reset and power forms unless an open change allows them and no pause, hold or out-of-service mark covers the machine. `ttp guards --selftest device` proves it with fake tools. A scrubbed environment, a compiled program or a shell script that calls a tool by absolute path is not covered.

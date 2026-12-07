---
"tt-project": patch
---

A CPU-ceiling or checks CPU-quota scope that systemd-run cannot start at run time no longer fails the run: the command runs without a scope, a worker command or job at the lowest priority and a check at its own `checks.nice`, and the reason is printed once. Checks the daemon starts keep `checks.nice` when no scope holds them, as the docs say. The ceiling reuses the shared process table and names its probe-cache time.

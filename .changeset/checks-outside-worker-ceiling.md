---
"tt-project": patch
---

Check commands the daemon starts (`ttp checks`, push and landing checks, batch checks) no longer run in a worker CPU ceiling scope at the lowest weight while `worker_cpu_ceiling` is on. They run at `checks.nice` under the checks' load guard, or in their `checks.cpu_quota` group when one is set, so the ceiling no longer slows the checks that land work. Worker runs and detached jobs keep their ceiling.

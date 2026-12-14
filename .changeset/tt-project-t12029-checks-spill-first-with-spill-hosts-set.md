---
"tt-project": patch
---

`tt-project`:

- checks: with spill hosts set and no checks_local_max_load, this host's ceiling is spill_load_near x its cores
- checks: the default ceiling follows testslots.load_cores and _near's boundary, a stored null stays an explicit off, the why line names the rule in checks.out

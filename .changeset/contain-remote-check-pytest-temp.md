---
"tt-project": patch
---

Checks now keep pytest temporary files in runner-owned scratch: local checks pin pytest's temp-root override to their existing temporary directory, and remote checks use a private per-run directory that exit, signal and orphan cleanup remove, including behind environment-resetting wrappers.

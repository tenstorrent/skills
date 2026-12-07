---
"tt-project": patch
---

Every check command now keeps pytest temporary files in runner-owned scratch, removed when the command ends and swept after an owner dies. Local commands use managed allocations, and remote checks use a private per-run directory that exit, signal and orphan cleanup remove, including behind environment-resetting wrappers.

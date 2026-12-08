---
"tt-project": patch
---

Rollout re-arm takes the evidence it was built for: the fix task's own checks count once its landing is recorded on the deployed release, even when the push rebased the change, and checks run in the foreground count by the exit code their run recorded. `ttp checks --passed`, `--settle` and the daemon's checks waits read the exit code the same way.

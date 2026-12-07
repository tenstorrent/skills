---
"tt-project": patch
---

Keep rollout judging from stalling the daemon loop: the release-wave and GLM work judges run in background threads, a chat run's served model is recorded in its note when it ends, an older run's is read from its output tail once and kept in its run folder across restarts, GLM work verdicts apply after equivalent config reloads, and a failed judge keeps the last verdict.

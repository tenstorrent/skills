---
"tt-project": patch
---

Remote chat listeners use their own ssh connection instead of a shared ControlMaster, so concurrent listeners cannot exhaust the master's session slots. One-shot forwarded commands keep their existing connection behavior.

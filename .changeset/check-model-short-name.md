---
"tt-project": patch
---

A planned check now takes the check model when `waiting.check_plan.model` gives its short name while the quota alternates list holds its vendor id (before, the names never matched and the check fell to the core model), for tasks the user ordered or that answer a chat too. Each planned check's run note and run.json record the check model it tried, whether it started on it, and why not. A Sonnet-arm or user-ordered code task's planned check takes the check model too; a bounce, the holdout and every keep-core stay keep theirs, and the run note records why.

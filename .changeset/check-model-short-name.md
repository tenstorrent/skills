---
"tt-project": patch
---

A planned check now takes the check model when `waiting.check_plan.model` gives its short name while the quota alternates list holds its vendor id (before, the names never matched and the check fell to the core model), for tasks the user ordered or that answer a chat too. Each planned check's run note and run.json record the check model it tried, whether it started on it, and why not. A planned check of a code task on the code arm (Sonnet, Claude or a bounce to Opus) tries the check model too; the arm's other runs stay on their model.

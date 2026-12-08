---
"tt-project": patch
---

The chat bridge now ends a streamed call at its call limit (call_timeout_s), as it already did for whole-answer calls: a stream that keeps trickling tokens under the idle limit is cut at the deadline and counted as a hung call, with the same retry. The worktree sweep no longer treats a plain folder at a task's worktree place as that task's worktree: it is dropped from the kept list with one log line, and the checkout around it is never reported as the task's uncommitted changes.

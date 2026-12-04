---
"tt-project": patch
---

The wait-wake gate no longer skips a probe pass as "the answer its last turn already saw" when that
last turn did not end ok (cut off by a provider quota, a logout, a lost or killed run): such a turn
never acted on the answer, so the pass wakes the task. A turn that ended ok and handed the same wait
back still skips that pass once. The GLM share's capacity read-back note now says that
wait_skipped_urgent is judged by the task's priority now, not at its start.

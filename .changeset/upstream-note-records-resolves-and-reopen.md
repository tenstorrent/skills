---
"tt-project": patch
---

`tt-project`: a code task's waiting hand-off keeps its `resolves` notes when its `on_pass` becomes the final hand-off, so the push queue, the self-landed scan and `ttp upstream --resolve`'s version check see them. A pushed forward revert (`reverts:<id>` label) reopens the notes recorded fixed for the reverted task, so they read open instead of "fixed in" a version that no longer has the fix, and the fix task that re-lands it records them at its own version.

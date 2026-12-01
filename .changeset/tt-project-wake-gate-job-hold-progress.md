---
"tt-project": patch
---

Wait-wake gate: a wait on a detached job holds only while the job's log advances (within `waiting.wake_gate.checks_stall_s`). A job whose process lives but whose log has stopped may have ended its cells underneath it, so its missing exit code no longer holds the wait; the gate asks the watcher or wakes.

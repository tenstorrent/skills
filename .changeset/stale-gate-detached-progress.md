---
"tt-project": patch
---

The stale gate's exemption for a task whose own detached job still runs now holds only while that job shows progress: its log moved within `coordinator.stale_gate_progress_s` (default 5400 s). A job alive but idle longer raises its task and the promises it owns, and the event names the job and when it last moved.

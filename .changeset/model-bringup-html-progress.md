---
"tt-model-bringup": patch
---

Validate the plan, check telemetry and run multigoal by default. Reserve direct execution
for cases where the agent explains why the runner failed and cannot resume. Offer the
verified telemetry report at every stage start and resume. Warn about missing collection
and provide a local HTML fallback with live updates and a final offline snapshot.

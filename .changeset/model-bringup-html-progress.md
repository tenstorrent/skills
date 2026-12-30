---
"tt-model-bringup": patch
---

Validate the plan, check telemetry and run multigoal by default. Reserve direct execution
for cases where the agent explains why the runner failed and cannot resume. Offer the
verified telemetry report at every stage start and resume. Pause on unverified collection
unless the user approves the local HTML fallback. Surface worker questions and blockers
in the local report and let the coordinator relay replies on resume.

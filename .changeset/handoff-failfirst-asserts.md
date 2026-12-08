---
"tt-project": patch
---

GLM code hand-offs: the self-check's one send-back also asks for a new test that fails with the fix reverted (fail-first, `worker.handoff_failfirst_cap_s`, 60 s, 0 off; a run cut short by its cap is skipped) and for any removed or changed assert of an existing test to be kept or justified on a `retired:` line quoting the spec.

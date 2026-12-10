---
"tt-project": patch
---

Coordinator wakes: a repeat stale_gate event folds by its gate (task, cause, machine or probe, and the task's gate labels), not by its reason text or the time the gate began, after any turn that met it; a changed machine, probe or task status, or the 6 h window passing, wakes again. Other high events fold as before.

---
"tt-project": patch
---

Spill host health check: the pytest import now runs with the pinned checks env first on PATH again behind the spill wrapper, as a real check run does, so a wrapper that sets its own PATH no longer marks a healthy host as failing. A wrapper that exits 75, or writes its refusal file, reads as busy instead of failing.

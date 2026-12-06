---
"tt-project": patch
---

A run's `gh pr edit --body/--body-file`, or REST PATCH of a PR body, is refused when the live PR description changed since the run last read it, or was never read in the run. The live text is saved in the run folder, so the run can merge its change into it and retry.

---
"tt-project": patch
---

GLM device route: a code task's Opus plan carries its ordered edits as `edit` steps, and the run is told to deliver
them itself (commit in its own worktree, `ttp checks`, `ttp push`) after the plan. A GLM run on a code task that ends
done with no commit past its start head goes back to Opus (or fails with "no commit" while bounce is off), unless its
hand-off gives a `no_change` reason.

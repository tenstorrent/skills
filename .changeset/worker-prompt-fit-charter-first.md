---
"tt-project": patch
---

Worker prompts over `worker.prompt_max_bytes` now give up the charter before memory: the charter digest drops
the goal lines the task's own charter block repeats whole, then that block and the digest lose their last
lines, and only then the memory block, which keeps its pinned entries (they lead it now). The binding
restrictions and the task itself are never cut. The text the daemon appends after the cut (start checks,
probe wakes, the GLM route's blocks, batch members) is counted against the cap, so the prompt sent fits it.

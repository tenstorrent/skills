---
"tt-project": patch
---

The daemon's worktree sweep runs far fewer git processes on a busy host: a worktree a reading task still holds is checked with git again only when it, its task, its readers or its landing changed (or after 30 minutes), and a sweep that ran out of time waits for the next timed sweep instead of running again at every tick. The disk guard's forced sweep still carries on at the next tick.

---
"tt-project": patch
---

Chat need lines: a hand-off's "Needs from you" now comes from the shared wait classifier (waits.py), so only an open ask, a user hold or pause, or a gate on a user marker file reads as a step for the user; a wait on the project's own jobs, checks, deploys or time reads "waits on ...; nothing is needed from you". A wait that ran out of tries ("still waiting after N tries: ...") reads as a wait on what it waited for, and as the user's only when its hand-off waited on a step of theirs. One that stopped moving ("no progress after N wakes ...") stays the user's when it waited on their step. A worker's own blocked words (its question, a "waiting for ..." line) and a failed dependency wait on the coordinator, with no claim either way. A queued task gated on a missing user marker now counts under "needs you" in `ttp status`, the overview and the web app; the overview tests another project's markers from its own settings and root and writes nothing into it.

---
"tt-project": patch
---

Chat need lines: a hand-off's "Needs from you" now comes from the shared wait classifier (waits.py), so only an open ask, a user hold or pause, or a gate on a user marker file reads as a step for the user; a wait on the project's own jobs, checks, deploys, time or a dependency reads "waits on ...; nothing is needed from you". A queued task gated on a missing user marker now counts under "needs you" in `ttp status`, the overview and the web app.

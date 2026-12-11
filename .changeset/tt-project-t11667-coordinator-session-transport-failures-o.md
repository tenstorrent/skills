---
"tt-project": patch
---

`tt-project`:

- a resume the network failed never counts toward a new session; its rerun resumes the same session after a growing backoff
- ttp detach --stop takes a job's path without its .rc, as it takes the bare name
- the coordinator session's transport backoff keys clear from one constant, and its rerun note names the wait with timefmt.dur
- ttp copy between two remote boxes of one site exits 7 with one plain line when the source cannot log in to the destination, instead of running an rsync that refuses two remote ends

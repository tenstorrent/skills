---
"tt-project": patch
---

`tt-project`:

- a resume the network failed never counts toward a new session; its rerun resumes the same session after a growing backoff
- ttp detach --stop takes a job's path without its .rc, as it takes the bare name

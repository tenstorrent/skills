---
"tt-project": patch
---

CI dispatch guard: on a host whose gh calls go through the workstation queue, `gh workflow run` on the branch of one of the project's tasks no longer needs a pr-watch record here; the workstation's queue checks the PR (open, its login's). The dispatch list still applies, and a repo with a PR in `no_post_prs` still needs the record.

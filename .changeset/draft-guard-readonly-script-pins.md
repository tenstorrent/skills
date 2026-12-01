---
"tt-project": patch
---

New setting `guards.readonly_api_scripts`: a list of sha256 digests of read-only GitHub API scripts that the worker hook's draft check no longer refuses to run. Any edit changes the hash, so the check applies again. Inline code, curl and `gh api` stay checked. Only the coordinator or the user may set it; a worker run's `ttp config` is refused, the same way as for `runner.host_commands`.

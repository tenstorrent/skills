---
"tt-project": patch
---

A spilled check now re-reads its project's spill hosts every minute while it runs. If its host is taken off the list (for example, added to the account's `checks.no_spill_hosts`), the run there stops within that minute as a host fault. It then runs again on an allowed host or here, and it never counts as a failing head or a revert. At the end of a spilled run, the cleanup on that host also removes this user's pytest temp folders (`pytest-of-<user>/pytest-<n>` under `/dev/shm` and `/tmp`) that killed or concurrent sessions left behind: only those unchanged for six hours whose pytest session has ended and that no process of the user works in or holds open. Set `TTP_REMOTE_PYTEST_ROOTS` to change where it looks; an empty value turns this off.

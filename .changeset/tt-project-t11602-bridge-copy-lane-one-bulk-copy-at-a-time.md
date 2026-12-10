---
"tt-project": patch
---

`tt-project`:

- bridge copy lane (one bulk copy at a time across a loopback-forward route, capped and resumable)
- bridge copy lane part 1 (lane, cap, resume, ttp copy); the rsync shim follows
- copy lane review fixes (ring gate reaches schedules, scp and RSYNC_RSH routes, signal exit codes, tests)
- copy lane test in the smoke list
- copy lane review fixes (reuse netwait route helpers and ssh ProxyCommand hops, scp -lN joined form, stdin file lists never retried, guide wording)

---
"tt-project": patch
---

Upstream notes: a note the maintainers' machine reopens after a revert now reads open at the filing project too. The send-back carries the reopen record, the receiving side applies it (no fixed-in version until resolved again), and a filer pulls a resolved note until it is acked so the reopen reaches it. A record kind it does not know is ignored.

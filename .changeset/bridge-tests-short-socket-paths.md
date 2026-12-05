---
"tt-project": patch
---

Tests: the bridge host watch and box link tests bind their stub agent sockets by a relative name, so a deep temp root no longer passes the Unix socket path limit and fails them.

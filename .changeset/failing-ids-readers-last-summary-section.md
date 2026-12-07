---
"tt-project": patch
---

Every reader of failing pytest ids for a check that starts pytest once now reads only pytest's last summary section: the tests gate, batch resume, the cap-test reader, the push queue, the daemon's shared-failure hold, the pre-stage's derived ids and `ttp checks`. A failing test that runs pytest itself no longer shows phantom failing ids. A check that starts pytest more than once is still read whole, and a log with no final summary still counts as not passed.

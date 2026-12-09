---
"tt-project": patch
---

`tt-project`: the test suite no longer resolves the live project it was started in. `TTP_TEST_HERE_ROOTS` limits which projects `here()` finds, and the tests set it to their temp folders. A run started from a project's worktree used to queue test notes in that project's outbox, and two held-machine outage tests failed there. Both now pass, and a new test shows that such a run never writes to the live outbox.

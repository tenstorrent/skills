---
"tt-project": patch
---

The daemon's unreviewed sweep no longer queues a push review for a head that holds nothing of the task's own to land: a task whose own commits, past another live task's unlanded head or the head it started from, touch only notes paths (NOTES.md, scratch/, tmp/, its tt-project/t<N>/ folder and `delivery.push_exclude_paths`) is skipped, so such a review can never push the other task's held commits. A queued task waiting on its own jobs or checks (including a probe that reads only its own run folders) gets no review yet even when urgent. Each skip is logged as "no review queued by the unreviewed sweep: <why>".

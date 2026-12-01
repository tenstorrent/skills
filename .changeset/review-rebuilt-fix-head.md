---
"tt-project": patch
---

A re-review of a fix branch rebuilt off the failed head it replaces now reviews the fix head: when the heads a review covers diverge, the reviewed head is the newest fix task in the review's chain, and a failed verdict is carried only onto the head the failed review judged, so a rebuilt fix is never closed by the verdict of the head it replaced. A review row with no labels (the coordinator's draft re-review) no longer breaks that walk: the chain lookup reads its labels when they exist and treats the row as unlabeled otherwise.

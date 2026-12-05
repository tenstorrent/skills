---
"tt-project": patch
---

A coordinator stop of a queued task's detached job now adds the stop note to the task spec read by its next attempt, while keeping the previous run's progress record. A sha identified as the head commit no longer counts as evidence that new tests failed on the base.

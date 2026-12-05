---
"tt-project": patch
---

A schedule's automatic repair task now carries the failure stint it answers (a `schedule_episode:` label naming the schedule and when its repair was queued). Dispatch holds and the waste ledger no longer treat a repair of a later stint, after the schedule recovered, as a duplicate of the earlier one by title; a second repair of the same stint, or one with no stint recorded, still is, and a `differs from #<id>` spec keeps its meaning.

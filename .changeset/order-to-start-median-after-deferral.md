---
"tt-project": patch
---

The coordinator's `order_to_start_min` wake metric is now the median minutes from when a chat-asked task could start to its first run, not the longest wait: each wait counts from when the daemon's ready check recorded the task ready on its first run (after `start_after`, `start_when`, a released hold or a requeue), or, for runs without that record, from its creation or the end of a `start_after` or `start_when` deferral before that run, less any time a pause or lend held one of its resources, so deliberate deferral is not counted as delay.

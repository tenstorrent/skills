---
"tt-project": patch
---

The coordinator's `order_to_start_min` wake metric is now the median minutes from when a chat-asked task could start to its first run, not the longest wait: each wait counts from the task's creation or the end of a `start_after` or `start_when` deferral it was given, whichever is later, so deliberate deferral is not counted as delay.

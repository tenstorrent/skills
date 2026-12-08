---
"tt-project": patch
---

A wait sleeping under a known outage now wakes as soon as its own probe answers anything but "not yet" (the route answers again), whatever its check plan, instead of sleeping until the outage record is cleared or expires.

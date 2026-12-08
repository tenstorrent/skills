---
"tt-project": patch
---

A wait sleeping under a known outage now wakes as soon as its own probe answers anything but "not yet" (the route answers again), whatever its check plan; a probe that times out still sleeps, instead of sleeping until the outage record is cleared or expires.

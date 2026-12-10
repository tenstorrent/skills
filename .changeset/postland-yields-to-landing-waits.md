---
"tt-project": patch
---

A post-landing check that fell back to a local checks slot, with spill hosts configured, now gives the slot up as soon as a landing check waits for a host-wide checks slot (queued, or parked under the load guard) while the host is loaded, and is re-queued to spill. It used to keep the slot for twice its median run time first, so landing checks waited behind it. Checks run inside a landing now write landing tickets in both queues, which the wait relied on but nothing wrote. Landing checks therefore also go ahead of older routine waiters for the next slot, within the existing bound for aged ones, and status lists them in that order.

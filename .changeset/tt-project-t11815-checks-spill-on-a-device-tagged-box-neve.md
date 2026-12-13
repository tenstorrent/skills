---
"tt-project": patch
---

`tt-project`:

- checks spill: a device-tagged box's alias lock is a device lock; a running spill yields to a queued device job
- checks spill: yield only to an exclusive taker; device tag reads beside_machine

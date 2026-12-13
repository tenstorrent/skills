---
"tt-project": patch
---

`tt-project`:

- checks spill: a device-tagged box's alias lock is a device lock; a running spill yields to a queued device job
- checks spill: yield only to an exclusive taker; device tag reads beside_machine
- checks spill: a device-tagged box's lock is held for the suite's ssh run only, freed when it ends
- checks spill: rename suite_hold to box_run_hold
- tests: keep testslots.suite_hold's name
- checks spill: a spill waits for another spill's run on a device-tagged box; pick test
- checks spill: one constant per line

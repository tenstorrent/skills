---
"tt-project": patch
---

`tt-project`:

- checks: tell the coordinator when runs start on an overloaded machine while spill hosts have room, with the setting that keeps them off
- checks: rename _room to _spill_room (unique name)
- checks: the stay-here event names why this run may not spill, skips spilled runs and picks from before the run
- checks: smoke-list one stay-local test

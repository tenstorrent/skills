---
"tt-project": patch
---

`tt-project`:

- ttp lock --cpu lets CPU-only holders share a machine while it has free cores; device and plain holders stay exclusive; lock-wait status and alert name the blocking holder kind
- the ttp lock --cpu worker rule rides the remote-machine rules so the worker prompt stays within its budget
- ttp lock --probe --cpu reuses the one busy exit path instead of a second return literal
- a machine tagged cpu-beside-device takes spilled CPU checks beside its device holders without holding or waiting on its machine lock

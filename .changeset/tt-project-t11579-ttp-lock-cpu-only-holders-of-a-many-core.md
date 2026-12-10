---
"tt-project": patch
---

`tt-project`:

- ttp lock --cpu lets CPU-only holders share a machine while it has free cores; device and plain holders stay exclusive; lock-wait status and alert name the blocking holder kind
- the ttp lock --cpu worker rule rides the remote-machine rules so the worker prompt stays within its budget

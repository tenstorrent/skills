---
"tt-project": patch
---

Queue waits keep the cap in force and the task's ready state at their start and end: the ready check records the limit, the runs counted against it (and how many have no live process) and whether the task was ready, and the daily throughput line classes each wait as capacity contention, idle eligible capacity, a blocked dependency, a lost runner or unknown; waits recorded before this say `unknown (not recorded)`.

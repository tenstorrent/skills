---
"tt-project": patch
---

Test hygiene: the stand-in worker runs that slot and dispatch tests start now end once the test process that started them is gone, so a test killed at its time limit before its cleanup no longer leaves a wait loop running for days.

---
"tt-project": patch
---

The wake gate includes a planned check's latest probe answer and match output in its decision fingerprint, so changed evidence is evaluated instead of replaying an earlier cached wake. Unchanged evidence can still reuse the memoized decision.

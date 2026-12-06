---
"tt-project": patch
---

The wake gate includes a planned check's latest probe answer in its decision fingerprint, so a changed answer is evaluated instead of replaying an earlier cached wake. Unchanged answers can still reuse the memoized decision.

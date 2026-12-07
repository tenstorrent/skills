---
"tt-project": patch
---

The push queue and the batch now keep a failed check's one-pytest flag beside its command in the stored detail and the failing-tip record, so the cap trim, the failed-review id list and the tip rerun read only pytest's last summary section even for a check marked with an explicit `pytest` key. `stopped_early` reads the same section, so a nested stop line before it no longer reads as a stopped run. The batch's first-failed entry asks for a cap probe by the same rule.

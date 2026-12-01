---
"tt-project": patch
---

ETA: the replay of `ttp eta --replay` learns each kind's history factor from the same rule the live estimator uses (obligation rows included, the configured clamp and minimum samples, a trailing week before each row), so its numbers measure what ships; a promise or order whose estimator raises still records its default due instead of rolling the batch back.

The replay builds each row's history and owner list once, and the history estimator no longer reads a run row that never started and ended before the ETA as a begun run.

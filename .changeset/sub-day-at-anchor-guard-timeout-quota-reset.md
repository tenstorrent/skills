---
"tt-project": patch
---

Schedules: a schedule with `at` and an `every` under a day now keeps its `at` slot (next run and window start anchor to it in the home zone) after a late or skipped trigger; `ttp schedules` notes an `at` that has no interval to apply to. GLM guard: an expansion timeout still hands the run back but is recorded under its own class, `guard_timeout`, so no reader counts it as a harmful step. Quota: the status and daily lines show the 429's own reset (the hold can run past it), and a cut run's limit note names the limit the 429 named (request or token, window) instead of always a token quota.

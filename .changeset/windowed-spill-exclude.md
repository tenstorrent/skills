---
"tt-project": patch
---

`delivery.checks_spill_exclude` also takes a windowed entry `{"host", "from", "until", "why"}` that keeps a host out only inside its window (`from` optional, `until` and `why` required, ISO times with an offset). The daemon drops an entry once its `until` has passed, in one logged change the review's config-change line shows with its window; a malformed entry is refused and nothing changes. Plain aliases work as before.

---
"tt-project": patch
---

A `ttp push`, push batch or express check that a spill host sent back here (an ssh drop or a busy host) no longer just waits at the load guard: while the guard holds it, it tries the spill hosts again every `delivery.checks_spill_after_s` and runs on the first that takes it, else here once the guard lets it. The spill probe back-off now has account keys, `checks.spill_backoff_s` (default 60 s) and `checks.spill_backoff_max_s` (default 900 s), and ends once a check runs on that host or `ttp checks --spill-probe <host>` gets an answer.

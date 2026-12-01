---
"tt-project": patch
---

ETA: a promise's expected finish is the measured history's finish times the kind's measured correction (`hist_factors`), with the critical-path walk kept as its shadow; a promise or order given no time is due at that finish instead of a fixed number of hours (the configured default stays where nothing is measured); a quoted due more than twice the estimate raises a promise_slack flag. `ttp eta --replay <project> [--days N]` gives the median actual/promised per source as recorded and as the estimator would have quoted it.

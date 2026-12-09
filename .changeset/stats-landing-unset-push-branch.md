---
"tt-project": patch
---

`ttp stats <project> --landing` on a project with no `delivery.push_branch` no longer crashes: it reports the spend and says the key is unset (`unset` in `--json`), leaving landed commits uncounted.

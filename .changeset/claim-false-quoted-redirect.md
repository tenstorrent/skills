---
"tt-project": patch
---

claim_false: a `>` inside quotes (an awk or sed program, also in an ssh remote string or an unbalanced command) is no redirect, so a file the run only read is no longer reported as written; real redirects, tee and cp targets are still found.

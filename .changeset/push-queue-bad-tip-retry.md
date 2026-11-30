---
"tt-project": patch
---

push queue: approvals all tried on a push branch tip that fails its own checks run again after `delivery.push_bad_tip_retry_s` (default 1800 s) instead of 6 h; an approval not yet tried that changes only tests goes alone at once, as it may fix the tip; with nothing approved the tip is never checked on a clock. `ttp push --queue` gives the next try and why.

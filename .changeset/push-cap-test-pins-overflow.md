---
"tt-project": patch
---

Tests: the host-cap push-checks test pins `TTP_CHECKS_PRIORITY_BEYOND_CAP`. Unset, push checks count toward the cap and wait behind a held slot, so the test spun for minutes and risked the required suite's time limit; it now runs in about 2 s regardless of account settings.

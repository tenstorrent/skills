---
"tt-project": patch
---

`tt-project`:

- checks spill: log each yield to a device job; a spill failure's confirming rerun stays off this host when checks_local_fallback is false
- checks spill tests: a flaky spill failure's rerun lands on another spill host

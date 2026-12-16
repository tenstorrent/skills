---
"tt-project": patch
---

checks: `ttp checks --tests <file>[::<test>]...` runs only the named tests through the project's plain local pytest check (same host routing and pinned env), to prove new tests without the full suite. The record carries `narrow`: it is never candidate evidence, a push check pass or a `--result --passed` pass, and it skips the added-test reruns.

---
"tt-project": patch
---

checks: `ttp checks --tests <file>[::<test>]...` runs only the named tests through the project's plain local pytest checks (same host routing and pinned env), to prove new tests without the full suite. Its record, `checks-narrow.json`, carries `narrow`: it replaces no full pass and is never candidate evidence, a push check pass or a `--result --passed` pass; it skips the added-test reruns. `--base <ref>` also runs each entry on that ref plus the head's files and reports fail-on-base / pass-on-head per entry.

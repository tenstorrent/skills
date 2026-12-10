---
"tt-project": patch
---

`tt-project`:

- ttp upgrade refuses with its own exit code (77) when a running harness task holds uncommitted files the release changes, so a deploy can skip and retry that project
- the upgrade overlap check reads the release diff without rename detection

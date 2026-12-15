---
"tt-project": patch
---

`tt-project`:

- Stop post-landing coverage recording from repeating, mark push lanes running
- Mark push lanes running without a per-check cap
- post-landing checks: rerun a suite cut short, then report it as not run
- post-landing checks: one outer rerun of a cut-short suite; tests for pass and not-run
- guide: a cut-short post-landing suite is rerun, then reported as not run
- post-landing checks: mark a pass after a cut-short run; update the cut-short tests

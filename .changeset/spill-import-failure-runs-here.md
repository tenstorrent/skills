---
"tt-project": patch
---

Checks that fail at import on a second spill host (a package the spill hosts' checks env lacks) no longer count as the head failing: they run again on the project host, whose result counts, never on a third spill host. The spill hosts' health probe imports pytest with `PYTHONNOUSERSITE=1`, as the checks do, even behind a wrapper that drops it, so packages only in the user's site no longer make a host look ready.

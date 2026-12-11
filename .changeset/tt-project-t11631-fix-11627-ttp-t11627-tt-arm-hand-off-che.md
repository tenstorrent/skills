---
"tt-project": patch
---

`tt-project`:

- TT-arm hand-off check asks for acceptance tests, sibling branches and a fix-round rerun
- guide lists the acceptance, siblings and rerun hand-off lines
- pre-review acceptance and sibling checks take changed functions from the diff's spans and need a test per sibling
- each listed sibling needs its own test; prompt names and/or clauses and rule tables
- acceptance patch check names the innermost changed def and skips unparsable files
- the acceptance, siblings and rerun prompt block is headed 'Before you hand off', so the pack strip cuts it like the other GLM blocks

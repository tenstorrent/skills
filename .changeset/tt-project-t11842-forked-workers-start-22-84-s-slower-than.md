---
"tt-project": patch
---

`tt-project`:

- Fork workers start from one background-compacted copy of the coordinator session, so none compacts at its start
- Providers without a compacted copy define no copy methods
- Fork copy: its cost books to the ledger from the build, it compacts on the coordinator's model, and a failure in the copy start falls back to the whole-session fork
- Fork copy: the build's marker is cleared only by its own caller, and the lead says the records stand as of now

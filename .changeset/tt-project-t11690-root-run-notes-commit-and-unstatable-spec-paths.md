---
"tt-project": patch
---

`tt-project`:

- gitguard: a task run in the project root may `git commit --only` literal paths inside the project's tt-project folder, outside its harness, state and worktrees folders
- sidefx: a spec path the worker cannot stat is skipped instead of aborting the side-effect scan

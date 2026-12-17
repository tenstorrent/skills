---
"tt-project": patch
---

ttp checks: a command after `--` that names the worktree by its absolute path (a shell's expanded `$PWD`, e.g. `env PYTHONPATH=<worktree> pytest`) now runs with that path relative to the checkout, so a full run splits by each part's host rule: the smoke and the extra suite spill while validate and other host-local checks stay here, with one verdict.

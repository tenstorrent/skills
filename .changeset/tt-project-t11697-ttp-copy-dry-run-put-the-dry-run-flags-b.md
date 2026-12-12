---
"tt-project": patch
---

`tt-project`:

- ttp copy: the size dry run puts its flags before the caller's arguments and drops a quiet flag that hides the stats
- ttp copy: the dry run's quiet filter reads option values as parse does
- ttp copy: rsync's value-taking long options the dry run must not read as flags

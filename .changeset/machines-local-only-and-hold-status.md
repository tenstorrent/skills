---
"tt-project": patch
---

`tt-project`: `ttp machines add --local-only` saves a machine in this host's list only, with no `ssh -G` check and no copy of the list to other hosts. `ttp machines status` (plain and `--json`) now lists a machine-wide hold as a pause, with its id, who set it and why, so it matches what `ttp lock --probe` enforces.

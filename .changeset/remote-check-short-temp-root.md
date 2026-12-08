---
"tt-project": patch
---

A remote (spill-host) check run keeps its temp files in a short folder of its own, `/tmp/ttp-rc-<id>`, instead of `.git/ttp-temp` under the run's checkout, so sockets tests bind in pytest's temp tree stay under the 107-byte AF_UNIX path limit. The run's end (a pass, a timeout or a cut-off) and the orphan and stale-folder sweeps remove that folder with the run's own; a tree a check left read-only gets write rights first, and a folder that still cannot be removed is one line in the run's output instead of rm's errors. Temp files of a remote check now always go to `/tmp` on the check host, whatever its `TMPDIR`.

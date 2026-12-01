---
"tt-project": patch
---

coordfix: a ttp help flag counts as a read only directly after the command word, so commands whose
subcommand takes a catch-all positional (`ttp lock on --help`, `ttp sandbox install --help`) are
changes again, and `ttp audit why`'s backfill carries over audit lines appended while it rewrites
the file, so no logged call is lost.

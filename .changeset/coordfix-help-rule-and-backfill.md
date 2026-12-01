---
"tt-project": patch
---

coordfix: a ttp help flag counts as a read only directly after the command word, so commands whose
subcommand takes a catch-all positional (`ttp lock on --help`, `ttp sandbox install --help`) are
changes again; and `ttp audit why`'s backfill and the hook's append share one lock on the audit file,
so a call logged while the backfill rewrites it is never lost.

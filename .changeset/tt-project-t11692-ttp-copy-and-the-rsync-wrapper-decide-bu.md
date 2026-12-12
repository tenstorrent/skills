---
"tt-project": patch
---

`tt-project`:

- ttp copy and the rsync wrapper: an upload of a big tree is sized by an rsync dry run (the size of the files that differ); a delta under `copy.bulk_mb` is sent rate capped without waiting for the bulk slot, and a dry run that fails or times out waits for the slot as before

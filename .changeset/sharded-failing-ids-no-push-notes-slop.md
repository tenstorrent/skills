---
"tt-project": patch
---

A check that shards one pytest command into several sessions, with one combined summary line, now has every shard's failures read as one complete list, so a post-landing run is no longer called interrupted; a single plain run reads only its last summary section as before. The hand-off de-slop gate leaves a `no_push` change's notes files (`NOTES.md`, `scratch/`, `tmp/`, `tt-project/t<N>/`) out of its scan, and a ticket-shaped file name (`ABC-12.txt`, `out/ABC-12`) no longer counts as an incident comment. Product code is scanned as before.

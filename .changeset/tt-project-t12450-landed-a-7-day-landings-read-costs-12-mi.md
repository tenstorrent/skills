---
"tt-project": patch
---

`tt-project`:

- landed: patch-id read of the push branch once per tip, not a git cherry per candidate
- landed: patch-id reads keep binary changes apart; the on-branch check skips the message read when every commit matches
- landed: rename the patch-id map reader so it does not repeat another module's name
- landed: each commit's patch-id is read once and kept, so candidates sharing a history do not re-read it
- landed: patch reads go through gitmemo, a failed patch-id is a failed read; landed() test over many replayed heads
- landed: the patch-id cache keeps only where commit ids name one history, and one clear never drops a read in flight
- landed: a timed-out or spent patch read propagates so the caller defers, instead of reading as not on the branch

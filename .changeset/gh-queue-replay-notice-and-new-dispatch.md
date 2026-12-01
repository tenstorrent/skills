---
"tt-project": patch
---

The gh queue now says when a write gets the stored answer of an identical earlier write: one stderr
line with the answer's age, saying nothing was sent. A caller that means to send an identical write
again (a second CI run on the same branch) sets `TTP_GH_NEW=<a new word>` or runs
`ttp gh-queue run --new <word> -- ...`; the word joins the dedupe key, the call goes through every
check a first call does, and its retries keep the same word. Plain repeats keep the 24 h dedupe.

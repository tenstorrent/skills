---
"tt-project": patch
---

A task branch that a review rebased and the push queue landed no longer reads as a dropped landing: the drop sweep and `ttp landed --task` count the branch's current head as landed when it is on the push branch, and `ttp task superseded` accepts a sha of a branch that landed as rebased, recording it against the head the task handed off.

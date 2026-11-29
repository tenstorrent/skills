---
"tt-project": patch
---

carry: the daemon's task branch head (`_branch_head`, read by the budget top-up and by the carry approval check) is read in the repo that holds the branch, so a project whose root is no git repo gets it; an inline review that errors writes a low `carry_fallback` event, and its fallback review is always queued or marked pending for a later tick, never neither.

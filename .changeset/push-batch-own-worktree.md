---
"tt-project": patch
---

Each push batch holds its worktree with a lock while it checks out, cleans and checks there. An express batch that checks beside another one and finds the tree held uses a tree of its own, removed when it ends, so neither batch's checkout or clean deletes the other's files; a tree left by a killed batch is swept by the next one. `ttp express` finalizes an express batch that has already stopped before it looks for the approved head, instead of refusing that head until the daemon's next tick; an alert that finalizing raises reaches the coordinator as an event.

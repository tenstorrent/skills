---
"tt-project": patch
---

A worker or reviewer run that starts from the coordinator's context on disk now has that block counted against
`worker.prompt_max_bytes`: the prompt is fitted with its size reserved beside the text the daemon appends after
it, so the whole prompt sent fits the cap. The order of cuts is unchanged: charter first, then memory down to its
pinned entries; the binding restrictions and the task are never cut.

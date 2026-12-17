---
"tt-project": patch
---

`tt-project`: an urgent message stays open until the coordinator posts a real reply in its chat or an owner task is attached to its order, recorded or linked. The daemon's own fallback line (a task-finished or status text posted with the fallback ref) and a reply that is only an acknowledgement ("Got it, on it.", "Working on it.") no longer close it. A reply that opens with ok, yes or thanks but names a task, a next step or a fact does close it, and the chat digest no longer holds such a reply as an acknowledgement. An ask or a reply to every chat does not settle one chat's message. The holding note now says whether a coordinator turn is running and since when, and what the reach ladder did with the message. A turn that is working is still not cut for it.

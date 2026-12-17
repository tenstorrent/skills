---
"tt-project": patch
---

`tt-project`: an urgent message stays open until the coordinator posts a real reply or an owner task is attached to its order. The daemon's own fallback line (a task-finished or status text posted with the fallback ref) no longer closes it, in the urgent ladder or in the must-act "no owner" check, and neither do the ack, the holding note or the escalated alert. The holding note and the escalated alert now say whether a coordinator turn is running and since when, and what the reach ladder did with the message. A turn that is working is still not cut for it.

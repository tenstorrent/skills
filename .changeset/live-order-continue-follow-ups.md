---
"tt-project": patch
---

A `continue:` follow-up of a task that serves an open order or promise is raised once to the coordinator as a Must act now item within 15 minutes of its hand-off when no task took it up and it was not dropped, with no model call; dropping it settles the item. Waiting hand-offs of such tasks now record their `continue:` follow-ups too, and follow-ups over the per-hand-off cap keep their own id instead of being lost in a note.

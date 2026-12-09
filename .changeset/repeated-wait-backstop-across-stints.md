---
"tt-project": patch
---

The coordinator's repeated-wait backstop (`repeat_waits_24h`) keeps the time of its last raise across a task's wait stints for 24 h, so a task that is requeued and comes back waiting no longer marks a coordinator turn as tricky each time; it raises again only after that many more waits. A changed reason, probe or owner within a stint still raises at once, and user messages, ask answers, failed reviews and must-act items still wake the coordinator at once.

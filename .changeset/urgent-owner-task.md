---
"tt-project": patch
---

`tt-project`: while a coordinator turn is running, an urgent message that is past its first-finding deadline with no real reply and no owner gets one light owner task from the daemon, without cutting the turn. The task reads the facts and posts the first finding in the message's chat with `ttp urgent-reply` (allowed to that task once, while the message is unanswered), and is attached as the owner of the message's order, so the urgent record closes. The running turn sees the task in its next digest and writes the full answer. At most one such task per message, none for a non-urgent message, a message answered in time, or when no turn is running. Setting `urgent_msg.owner_task` to false (default true) restores the earlier behaviour. A reply that is only an acknowledgement ("Yes.") now counts as the answer when the urgent message it follows asked a question.

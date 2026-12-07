---
"tt-project": patch
---

Urgent follow-up messages in a chat whose first urgent message is still unanswered fold into that episode: the chat gets one ack, one holding note and one 10-minute alert, the note and the alert naming every message they cover, and a message after the reply, or an hour after an unanswered first one, starts a new episode. The alert reads the live coordinator turn state ("a coordinator turn has been running since 09:39", or "no coordinator turn is running") instead of the state when the message arrived. A waiting task whose retry timer ran out with no probe answer kept (after a restart or a re-pointed probe) is still held by its own `retry_when`, so it raises no "urgent start" alert until the wait ends.

---
"tt-project": patch
---

A finished reply-chat task's fallback outcome line is skipped when a coordinator reply in that chat already reported the task: its `delivers` names it or its text names it as 'task #N' (linked or plain), including a reply sent after the task's last run ended but before the fallback was armed, as a landing arms it after the reply. A reply naming the task before its run ended, and a task no reply named, keep the fallback.

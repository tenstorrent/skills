---
"tt-project": patch
---

A finished reply-chat task's fallback outcome line is skipped when a coordinator reply in that chat already reported the task: its `delivers` names it or its text names it as 'task #N' (linked or plain), including a reply sent up to one reply window before the fallback was armed, as a landing arms it after the reply. A task no reply named keeps its fallback.

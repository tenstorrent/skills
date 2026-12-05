---
"tt-project": patch
---

coordinator: `task #ACTION<n>` in a reply or notify is filled with the id of the task_add at action index n, and a text that keeps an unfilled placeholder (a rejected or missing task_add, `<id>`, `%s`, `{task}`) is refused so the coordinator fixes it the same turn.

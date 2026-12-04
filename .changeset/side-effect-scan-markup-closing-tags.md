---
"tt-project": patch
---

The hand-off check no longer reads a markup closing tag (`</pre>`, `</h2>`) in text a command writes (a heredoc, an echoed page, inline code) as a path written outside the task's folders; real writes and input redirects are still found.

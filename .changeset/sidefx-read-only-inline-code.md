---
"tt-project": patch
---

GLM records guard: inline code that only reads a records file (a heredoc with `open(p)`, `open(p, 'rb')`, `Path.read_text`, a string's `.replace("Z", "+00:00")` or a datetime's `.replace(tzinfo=...)`) is no longer refused as a write. An `open()` counts as writing only with a write mode string (w, a, x or `+`), and a `replace(` call is a write unless it is a string's replace of a literal holding no `/`, `~` or `.` or a keyword call like `.replace(tzinfo=...)`. Real writes stay refused.

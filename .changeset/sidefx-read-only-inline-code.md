---
"tt-project": patch
---

GLM records guard: inline code that only reads a records file (a heredoc with `open(p)`, `open(p, 'rb')`, `Path.read_text`, or a datetime's `.replace(tzinfo=...)`) is no longer refused as a write. An `open()` counts as writing only with a write mode string (w, a, x or `+`), and `.replace` only with a path, a Path or a plain name as its argument. Real writes stay refused.

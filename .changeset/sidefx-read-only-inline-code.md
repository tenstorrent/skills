---
"tt-project": patch
---

GLM records guard: inline code that only reads a records file (a heredoc with `open(p)`, `open(p, 'rb')`, `Path.read_text`, or a string's or datetime's `.replace`) is no longer refused as a write. An `open()` counts as writing only with a write mode (w, a, x or `+`), and `.replace` only with a path argument. Real writes stay refused.

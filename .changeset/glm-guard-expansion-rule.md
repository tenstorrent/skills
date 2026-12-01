---
"tt-project": patch
---

The GLM guard's expansion rule no longer refuses a command whose only `$VAR` sits inside the body of a `python -c` string or a Python script written by a heredoc, or inside a quoted `grep` pattern: the shell fills in nothing there, and the write rules still judge what the program does at run time. A program name or a write target that comes from an expansion, `eval`, or a loop over a list the guard cannot read stays refused.

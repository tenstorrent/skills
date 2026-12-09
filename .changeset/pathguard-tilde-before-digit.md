---
"tt-project": patch
---

pathguard: a `~` before a digit (prose like "~13.5 kW", a shell dir-stack entry, a bitwise not) no longer counts as a home reference, so a script that runs argv-reading inline code and names a protected folder's base name only in a scratch path is no longer refused. Real writes under a protected folder still are.

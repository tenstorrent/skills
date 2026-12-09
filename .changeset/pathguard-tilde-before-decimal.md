---
"tt-project": patch
---

pathguard: a `~` before a decimal (prose like "~13.5 kW") no longer counts as a home reference, so a script that runs argv-reading inline code and names a protected folder's base name only in a scratch path is no longer refused. Real writes under a protected folder, a dir-stack `~0/` or `~1/` included, still are.

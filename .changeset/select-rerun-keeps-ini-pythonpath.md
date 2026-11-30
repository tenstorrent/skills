---
"tt-project": patch
---

Failing-test rerun: the select option now names the plugin folder plus the project's own ini pythonpath, so a `-p` plugin its ini addopts load from that path still imports on pytest 8.4+; the shipped remote folder is quoted.

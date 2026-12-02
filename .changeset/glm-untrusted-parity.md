---
"tt-project": patch
---

`tt-project`: a GLM-arm run of a task that reads untrusted text now gets the same untrusted command rules as the Claude Code hook (no environment dump, credential read, foreign push or gh/curl write). A new `route.glm_work.untrusted_ok` setting (default off) lets such tasks take the GLM routes with every other keep-on-core check unchanged. The code arm's daily guard reports and logs when a trip recorded under an older rule is released.

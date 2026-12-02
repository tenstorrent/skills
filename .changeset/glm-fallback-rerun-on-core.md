---
"tt-project": patch
---

A run on the GLM work route that falls back on its own (a crash, a timeout or no hand-off) is rerun on the core
provider, as its feed line says, instead of on GLM again. Its follow-up tasks may still go back to GLM.

---
"tt-project": patch
---

worker template: workers never enumerate the environment, directly or indirectly; they read only named non-sensitive variables, and a command a guard refuses is a finding that still gets a hand-off.

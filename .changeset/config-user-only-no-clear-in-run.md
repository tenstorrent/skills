---
"tt-project": patch
---

`ttp config` inside a run now refuses every write to a user-only key, empty forms (`''`, `[]`, `{}`, `null`) and removals included: an account key such as the spill pool is no longer cleared by a run that probes the syntax. The account ban list refuses `null` and `""` as a removal too. The error names the key and says to hand the user the exact command. The user's own shell is unchanged.

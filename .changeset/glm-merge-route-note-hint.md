---
"tt-project": patch
---

`tt-project`: work that merges, lands or promotes a branch (onto main, a release or rollout branch, or a canary's promote) starts on the core provider, not GLM. A GLM device plan step `ttp audit why ... --serves t<id>` passes, as does a bare `ttp audit why` (read as its help). A GLM run's `ttp note --to` or `--reply` stays refused, but as a redirect: the run puts the note's text in its hand-off for the coordinator and goes on. A device gate waits only when ssh could not reach its host; an alias that does not resolve, and a gate that ran on its host and timed out, go back to Opus.

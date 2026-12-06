---
"tt-project": patch
---

rollout re-arm: `ttp rollout arm --replay RUN` with a bare run id that exists in both the re-armed project and this one now reads the run of the `--fix` task, and refuses naming both result files when that does not settle it; every refusal names the file it read. A run that went into a model-free wait keeps "waiting" in its result.json, so a replay whose task is done and which was its last run now counts, measured on the run's own end, by its id or its result path. The `gh api` queue's GET-only gate uses the shared GraphQL rule, and the guard no longer rewrites a host-stripped `api/graphql`. The share report names the TT models where it counted them as GLM (`reviews_on_tt`, "TT bad output by day"), and ctxfork exposes `FAMILIES` for it.

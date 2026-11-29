---
"tt-project": patch
---

`tt-project`: a worker's system prompt is smaller (about 5.8 kB less for a large charter). The charter's Goals and Resources leave out untagged blocks that name the coordinator or the daily review and no worker; a `[workers]` or `[coordinator]` tag still decides, and the header counts the left-out items. Shared-cluster rules turn on only with `guards.slurm` or a used machine tagged slurm or cluster, never from charter or task prose. Some worker.md rules a hook already enforces are shorter. Restrictions and user corrections stay verbatim.

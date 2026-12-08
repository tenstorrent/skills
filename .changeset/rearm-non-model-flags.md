---
"tt-project": patch
---

Rollout run re-arm: only a flag whose registry entry routes work to a model (`arm`) needs the replay's model to have served the project's recent runs. Any other flag re-arms on a replay whose `ttp checks` passed on a head holding the fix: the fix task's own head (from an earlier run of that task when the replay run recorded no checks, and its pre-rebase head once all of its commits are in the release the project runs) or a later run's head with every fix commit on it. Failed checks and a head without the fix are refused.

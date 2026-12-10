---
"tt-project": patch
---

Checks spill: a slow ssh login or a cut link (`Connection reset by` or `closed by`) is not held against a spill host: the probe waits 30, 60 and 90 s and a final stall or cut is not backed off or counted as a failure, while a real refusal still is. New `delivery.checks_local_max_load`: while this host's 1-minute load is above it, a check that can spill (`ttp checks` in a worktree, push-queue and post-landing checks, one rule) waits for a spill host that is up but busy (`ttp checks` retries after 60 s doubling to 10 min; push-queue and post-landing runs are re-queued); an urgent run may still run its smoke checks here at nice 19 and idle IO; with no spill host set, or every one held, excluded or out of reach, the run goes on here.
The spill pre-run hook (`checks.spill_pre_cmd`) now gets 90 s, the probe's widest window, instead of 30 s.

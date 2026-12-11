---
"tt-project": patch
---

Wakes that decide nothing, part 2: the existing high-event pre-screen (`highfold.screen`) also settles, without a model run and counted in the daily review under gate `prescreen`, a high event an open task owns, one unchanged since it was last handled within `coordinator.high_fold_window_s`, and one about a paused resource; critical events and any naming a user message still wake. A watcher observation whose schedule names a paused or known-outage machine or resource is stored muted and counted instead of waking, with no `observation_mute`. `ttp machines outage --end-when <probe>` keeps a known outage open: at expiry a failing probe extends it by 2 h (7 days at most), the renewal is noted in the daily review instead of a page, and a passing probe ends it; a probe that always succeeds is refused.

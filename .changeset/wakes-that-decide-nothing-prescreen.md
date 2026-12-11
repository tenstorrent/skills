---
"tt-project": patch
---

Wakes that decide nothing, part 2: the existing high-event pre-screen (`highfold.screen`) also settles, without a model run and counted in the daily review under gate `prescreen`, a high event an open task owns (its spec carries the event's fingerprint) and one about a machine or resource that is paused or under a known outage (within `coordinator.high_fold_window_s`); critical events and any naming a user message still wake. A watcher observation whose heal check is on a paused or known-outage machine or resource is stored muted and counted (gate `watcher`) instead of waking, with no `observation_mute`. `ttp machines outage --end-when <probe>` keeps a known outage open: at expiry a failing probe extends it by 2 h (7 days at most), the renewal is noted in the daily review instead of a page, and a passing probe ends it; a probe that always succeeds is refused.

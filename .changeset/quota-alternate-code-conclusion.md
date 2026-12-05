---
"tt-project": patch
---

quota alternates: a code task whose spec has a `conclusion:` line is no longer kept off a quota alternate or shed for its line alone, as the code arm already reads it (the coordinator reads its hand-off and Opus reviews it). A paced or quota-shed code run, a worker wake of it included, now starts on an alternate with room before core. Work, question, plan, review, coordinator, chat-reply and device runs are unchanged. New `waiting.check_plan.model` (unset: no change): a planned check of a non-device, non-chat-reply code or work task starts on that listed alternate while it has room, inside the route that decides the run (a Claude holdout, arm or keep-core run keeps its route). A spec that only talks about "device runs" is no longer read as device work; an ordered device step still is. The same narrowing applies to the device-action floor and the hard run class: device tests named with no ordering verb no longer raise either.

A task whose spec orders a broker job, an ssh or scp call or a machine-ledger write is device work for every reader of `deviceplan.device` (ranked swaps, quota alternates, the device plan), as `glmwork.keeps_core` already read it.

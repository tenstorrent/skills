---
"tt-project": patch
---

A coordinator session now compacts only once the size a compaction leaves is at most
`coordinator.session.compact_target_frac` (0.5) of the trigger, so the next several wakes do not
compact again; before, the trigger sat about 100k tokens over a floor that fixed overhead made large,
and every wake compacted (6 to 11 minutes and about $2 each). The restore block after a compaction
shrinks its chat tail and older wakes to a tenth of that target (memory, order ledger and note are
kept), and a compaction that grows the session or leaves more than the target is logged as a fault.

A model id the installed Claude Code does not know gets a 200k window that its compaction switch
cannot raise, so the session compacted on every turn whatever the trigger; the harness now asks the
CLI for the model's window (no API call), keeps the trigger under it, and runs the `[1m]` form of the
id when `coordinator.session.context_window_tokens` asks for more. An id the
CLI does not know also runs as its `[1m]` form without any setting when the previous version of its
family has a larger window; ids the CLI knows are never switched. A wake on that `[1m]` form that fails
because the API refuses the id makes the later wakes run the id as configured. Another rejected request on that form keeps it, and asking a model's window starts the CLI at most twice.

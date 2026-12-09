---
"tt-project": patch
---

A check run starts on the project's own host only while the host's 1-minute load plus the workers of runs started in the last minute and the run's own test workers (counted up to just under the cores, so a lone run always starts on an idle host) stays under its online CPUs (every hardware thread, as the load average counts them all; `checks.load_cores` or `TTP_CHECKS_LOAD_CORES` overrides the count; `checks.load_guard`, 0 turns it off). Over that, the post-landing suite re-probes the spill hosts and goes to one that answers; every local run that takes test slots (push checks, the post-landing suite, `ttp checks`) otherwise waits, re-checking every few seconds with no model call and showing the reason in status. No load pass, push wait bound or urgent priority lets a run start over it: push and urgent runs wait for the load to drop too, keeping their place at the front of the host's line.

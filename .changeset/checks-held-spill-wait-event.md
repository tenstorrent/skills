---
"tt-project": patch
---

Checks waiting on a held project host with every spill host refusing now raise one `queue_wait` event after five minutes (`checks.spill_wait_event_s`), with the project hook's complete output first and every host's full refusal. The spill progress line keeps the same order, and `ttp detach`'s default local-host wait suggests `--step none` for jobs that run nothing there.

---
"tt-project": patch
---

Checks waiting on a held project host with every spill host refusing now raise one `queue_wait` event after five minutes (`checks.spill_wait_event_s`), with the project hook's complete output first and every host's full refusal. The spill progress line keeps the same order, and `ttp detach`'s default local-host wait suggests `--step none` for jobs that run nothing there. The held-host item is retired as soon as the host is no longer held, the daemon settles the item of a checks process that died, and its text is cut at 20,000 characters.

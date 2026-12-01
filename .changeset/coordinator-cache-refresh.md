---
"tt-project": patch
---

The coordinator's idle cache wake is a cheap refresh instead of a full turn: while work is open
or a look is due within the hour, the daemon replays the last session wake's recorded request
(same argv, environment and cached input blocks, a one-line answer prompt, 1-hour cache
lifetime), so the session's prompt cache stays warm at the read price; each refresh adds that
one exchange to the session transcript. The refresh replaces the cache-wake coordinator turn,
extends to work that only waits (queued, not running), and its spend is booked under a
"cache-refresh" ledger source.

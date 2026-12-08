---
"tt-project": patch
---

A detected host sleep pauses the heal check unknown clock, each command schedule's `grace_min` clock and the watcher quiet-close clock, so a laptop host whose checks answer "not yet" through the night no longer pages for the night's minutes, and a keyed watcher issue no longer closes and reopens (counted as noisy) across a sleep. Back-to-back sleeps split by a short dark wake are kept as one, so a laptop that wakes every few minutes for days keeps its whole sleep on record.

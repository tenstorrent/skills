---
"tt-project": patch
---

Daemon CPU: the detached-job sweeps (closing finished records, the spend cap) find recent job registries from a small index kept beside the runs folder, with a full scan of the runs folder at most every 10 minutes, instead of checking every run folder each minute. Detached push markers are parsed once per change instead of several times per tick.

---
"tt-project": patch
---

Spill health: a health-check failure the ssh shim marks as healing itself (a name that does not resolve, a route down, or a refused connection start the host limits) is one low transient event, never the high every-host config fault; the transient event is deduplicated per failing host set, so a changed set is reported again inside the window.

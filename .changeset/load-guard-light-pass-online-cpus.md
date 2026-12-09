---
"tt-project": patch
---

A light check run (a small suite, or one whose recorded median run is at most 5 minutes) that has waited `checks.push_load_wait_s` under the load guard while the other load passes are held now starts on its own light pass, one at a time, so its wait is bounded. The local start gate compares the 1-minute load average with the host's online CPUs (every hardware thread) instead of its physical cores, so a host with half its threads idle no longer holds checks; `checks.load_cores` still overrides the count.

---
"tt-project": patch
---

The spend projection no longer takes a reading far below the period's earlier total (a partial sum or a short-lived reset) as the base of its slope: it is bridged, so the next true total is not read as a huge burn and a single jump makes no false "reaches the cap" line.

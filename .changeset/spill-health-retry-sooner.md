---
"tt-project": patch
---

Checks spill: a spill host that failed its health probe is probed again after a minute (doubling per failure in a row, up to 4 minutes) instead of every 10 minutes, so a route that came back rejoins the spill pool within minutes; a host that keeps failing backs off, and one pass does not clear the count, so a flapping host keeps backing off.

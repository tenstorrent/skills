---
"tt-project": patch
---

A whole-box heal check whose route alone fails (the box is not known bad) now stays one low observation
for a grace (the check's own `grace_s` when set, else 30 minutes) and queues no self-fix task; past the
grace it escalates as before, and a route that reads again ends the episode quietly.

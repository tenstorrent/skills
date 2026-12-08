---
"tt-project": patch
---

A repeat high-severity event about a machine under a known outage (`ttp machines outage`) no longer wakes a new coordinator turn. The outage's first event of each kind still wakes; later ones of the same kind (repeat must-act stale-gate items included, one per task waiting on the dead route) join its episode, are settled without a model run and are counted in the wake stats (gate `outage`). Another machine, a new kind of event, user messages and deadline work still wake as before. When an episode that folded events ends (no known outage left on the machine; renewing it does not end it), one event says so and wakes the coordinator once.

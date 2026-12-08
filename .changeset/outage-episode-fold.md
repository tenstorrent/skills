---
"tt-project": patch
---

A repeat high-severity event about a machine under a known outage (`ttp machines outage`) no longer wakes a new coordinator turn. The outage's first event of each kind still wakes; later ones of the same kind join its episode, are settled without a model run and are counted in the wake stats (gate `outage`). Another machine, a new kind of event, user messages and deadline work still wake as before. When an episode that folded events ends, one event says so and wakes the coordinator once.

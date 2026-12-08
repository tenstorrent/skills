---
"tt-project": patch
---

Push, landing and push-batch checks that found no spill host at start and then wait on the local load guard now try the spill hosts again, at most once a minute, and move to the first one that takes them, with delivery.checks_spill_first off too. With no spill hosts, or all refusing, they wait here as before.

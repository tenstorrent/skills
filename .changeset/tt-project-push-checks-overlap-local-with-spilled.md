---
"tt-project": patch
---

`tt-project`: a push check with `"parallel_with_previous": true` that runs on this host starts while the check before it runs off this host (a spill host or its own `"host"`), instead of waiting for it. It takes the check slot the run gives it (none for a light check) when the round holds none here. Results and verdicts stay per check (output lines in the push log lead with the command) and a failure in either fails the round; a check without the flag runs in order as before. Only a push to the push branch reads the flag; `ttp push --own`, `ttp land` and `ttp checks` run the checks in order.

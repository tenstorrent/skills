---
"tt-project": patch
---

A check past its wall limit stays alive longer between output lines on a loaded host: the quiet window scales with the check host's load, and a load that falls never shrinks it while the check is quiet. The silence limit still ends a check with no output, so under the default 600 s silence limit the window reaches about 3.3 times its base; only a check with no silence limit gets the full eight times. The existing stretch ceiling is unchanged. Each path-sensitive nested pytest now has bounded process-tree idle and running timeouts and does not inherit an outer pytest selection, so a slow nested run cannot hang the suite.

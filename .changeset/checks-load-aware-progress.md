---
"tt-project": patch
---

A check past its wall limit stays alive longer between output lines on a loaded host, up to eight times the base quiet window, while a check with no output still times out. The path-sensitive nested pytest check now has a bounded process-tree timeout that reports a clean failure instead of hanging the suite.

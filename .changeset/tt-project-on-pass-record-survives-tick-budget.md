---
"tt-project": patch
---

A waiting task's on_pass_cmd hand-off is now recorded after one start even when recording it runs past the tick step's budget: the record runs without being cut off, the slow prefetch is skipped once the budget is spent, and a failure while recording keeps the result on disk and shows `on_pass_cmd ended, hand-off not recorded: <reason>` instead of `running its on_pass_cmd`. A valid result an earlier start of the same wait left (command unchanged, clean exit) is adopted, never run again. The daemon counts the starts of one wait's command and raises one `on_pass_restarts` alarm to the coordinator at the third.

---
"tt-project": patch
---

A task whose pinned model cannot take an input type is no longer re-dispatched to it. When a run on a pinned model ends without a hand-off that stands, after the chat bridge dropped an input block it could not pass on (`[image omitted]`, counted in the bridge's stats as `omitted`) or after an error saying an input type is not supported, the task is blocked as `capability_mismatch` with no attempt spent, and one coordinator event names the task, the pinned model and the missing input type. The pin stays as set. Models declaring their accepted input types, and a `needs_input:` spec line, are not part of this change.

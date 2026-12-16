---
"tt-project": patch
---

A task whose pinned model cannot take an input type is no longer re-dispatched to it. When a run on a pinned model ends without a hand-off that stands and its provider error says an input type was omitted or is not supported (`[image omitted]`, `does not support audio input`), the task is blocked as `capability_mismatch` with no attempt spent, and one coordinator event names the task, the pinned model and the missing input type; the pin stays as set. New config `runner.model_inputs` maps a model to the input types it accepts (default empty: unknown, never blocks), and a `needs_input: <type>` line in a task spec makes the dispatcher block the task the same way, before any run, when the pinned model's declared list lacks that type.

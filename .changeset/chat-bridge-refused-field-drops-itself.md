---
"tt-project": patch
---

chat bridge: a request field the upstream refuses (a 400 naming it) is dropped alone for the rest of the run; the other effort, sampling and cache fields stay.

worker prompt and wait reference: a not-yet probe prints the same line each time (progress goes in a file), or `probe_match.wait` names it, so the wake gate does not start a run for changed progress text.

chat bridge: a stream refusal is kept per model (a swapped-in model streams again); a whole answer whose stream sent its finish and usage and then went quiet before `[DONE]` is complete, not hung; a whole answer with no usage from the upstream is counted as an estimate (`usage.estimated`).

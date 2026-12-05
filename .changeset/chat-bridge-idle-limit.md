---
"tt-project": patch
---

chat bridge: a streamed call that sends no byte for the idle limit (default 120 s, `providers.chat.idle_timeout_s`, per model `providers.chat.vendor_values.<word>.idle_timeout_s`, 0 = off) is cut at once and answered as a retryable error instead of waiting the 600 s timeout. Hung calls are counted in the run's `faults.hung` and in each model's `quota/_models.json` call counts (`calls.hung`). A non-streamed call (a whole answer) has no byte before its end, so it keeps the full timeout: such a stall is not cut early. A relay stream cut mid-answer closes the connection, so a keep-alive client sees the broken stream at once.

---
"tt-project": patch
---

chat bridge: a streamed call that sends no byte for the idle limit (default 120 s, `providers.chat.idle_timeout_s`, per model `providers.chat.vendor_values.<word>.idle_timeout_s`, 0 = off) is cut at once and answered as a retryable error instead of waiting the 600 s timeout. Hung calls are counted in the run's `faults.hung` and in each model's `quota/_models.json` call counts (`calls.hung`). A non-streamed call (a whole answer) is asked of the upstream as a stream and assembled from it, so it gets the same limit; an upstream that refuses a stream gets the plain request. A relay stream cut mid-answer closes the connection, so a keep-alive client sees the broken stream at once.

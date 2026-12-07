---
"tt-project": patch
---

chat provider: a model call that gets no answer within the call limit (`providers.chat.call_timeout_s`, default 420 s, 0 = off) is cut and answered as a retryable "endpoint did not answer" error, counted hung. Capacity, quota and pace waits count toward it. The mini agent retries a failed call 3 times (was 10) with its own call timeout just past the bridge's, then exits on the error so the run falls back.

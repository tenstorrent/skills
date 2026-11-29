---
"tt-project": patch
---

The daily worker prompt-size line counts a system prompt a provider inlines into `prompt.md` once, not twice, so the median bytes and the runs over `worker.prompt_max_bytes` match what the worker was sent.

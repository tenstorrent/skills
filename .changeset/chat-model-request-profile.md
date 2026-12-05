---
"tt-project": patch
---

chat provider: three vendor levers, off until set, for per-model A/B tests: `max_tokens_floor` (raises a cap that is set), `cache_key` (a per-run `prompt_cache_key` or `user`) and `stable_start` (the client's environment section moved to the end of the system text), read from `providers.chat.vendor_values.<word>`; `preserve_thinking.models` keeps reasoning for listed models only.

---
"tt-project": patch
---

chat bridge: the idle limit also covers whole-answer calls (relay on `/v1/chat/completions`, forward on `/v1/messages`). The bridge asks the upstream for a stream, reads it under the idle limit and builds the whole answer (content, `reasoning_content`, tool calls with full arguments, finish reason, usage with cached tokens); a silent upstream is cut, counted as hung and retried. The code arm's hourly cap and per-arm table also read hung calls: a hung share of 5% or more lowers the cap like a refusal.

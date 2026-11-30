---
"tt-project": patch
---

chat bridge: a tool result over `providers.chat.tool_spill_chars` (default 4000, 0 = off) reaches the model as its head and tail plus the path of a run-dir file holding the full text, with no extra request. Half the runs (`providers.chat.tool_spill_ab_pct`, default 50) are in the spill arm, the rest count only; the arm, results over the limit, and chars in and sent are recorded under `bridge.spill`.

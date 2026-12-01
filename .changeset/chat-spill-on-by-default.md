---
"tt-project": patch
---

chat bridge: the tool-result spill now covers every chat run by default (`providers.chat.tool_spill_ab_pct`, default 100, was 50); a project that wants a holdout or the spill off sets the key to 50 or 0 as before.

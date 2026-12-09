---
"tt-project": patch
---

A resumed worker run's coordinator context (open orders, the latest note, the chat since) is capped by `coordinator.session.worker_delta_chars` (default 3500) and by the prompt cap's headroom, so it no longer pushes worker prompts past `worker.prompt_max_bytes`. The open order ledger is never cut; the oldest chat goes first, then the note keeps its newest part. A note unchanged since the resumed run started is named by its file only.

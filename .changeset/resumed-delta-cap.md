---
"tt-project": patch
---

A resumed worker run's coordinator context (open orders, the latest note, the chat since) is capped by `coordinator.session.worker_delta_chars` (default 3500 bytes) and by the prompt cap's headroom, so it fits what `worker.prompt_max_bytes` leaves. The open order ledger is never cut; the newest message comes next, then the note (its newest part when it does not fit), then older chat. A note the resumed run's prompt already carried whole is named by its file only.

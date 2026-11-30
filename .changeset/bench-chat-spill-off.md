---
"tt-project": patch
---

bench: a chat-bridge bench cell sends tool results whole (the tool-result spill is off) unless the bench config sets `tool_spill_ab_pct`, which then picks each cell's arm as a live run's does. Each bench row records `spill_arm` ("off", "spill" or "control") and `spilled`, so a later bench can split its rows by arm. Live runs keep their own A/B.

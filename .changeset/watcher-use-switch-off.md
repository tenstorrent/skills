---
"tt-project": patch
---

Jev uses: the daily review also switches off a chat-watcher use (wait-wake gating, wake tier) once at least `jev.watcher_min_changed` (default 4) of its decisions changed the rules' choice in the window and more than half of them were wrong. A wrong skip now counts against the watcher's estimated saving at its per-skip saving. The use is reported once and stays off until `jev.uses.<use>` is set to "on".
